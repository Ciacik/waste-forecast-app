"""
FastAPI backend untuk aplikasi Prediksi Limbah Harian.

Jalankan:
    uvicorn main:app --reload --port 8000
"""

from __future__ import annotations

import io
import logging
import os

import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

from ml_pipeline import (
    DEFAULT_MODEL_TYPE,
    FORECAST_DEFAULT_DAYS,
    FORECAST_MAX_DAYS,
    FORECAST_MIN_DAYS,
    MODEL_TYPES,
    PipelineError,
    run_pipeline,
)

logger = logging.getLogger("waste_forecast")

MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB

# Format file yang didukung (ekstensi dicek case-insensitive)
CSV_EXTENSION = ".csv"
EXCEL_ENGINES = {".xlsx": "openpyxl", ".xls": "xlrd"}
ALLOWED_EXTENSIONS = (CSV_EXTENSION, *EXCEL_ENGINES)

# Petunjuk nama kolom tanggal untuk mengenali nomor seri tanggal Excel (mis. 45292)
DATE_NAME_HINTS = ("date", "tanggal", "tgl", "waktu", "time")
EXCEL_SERIAL_MIN, EXCEL_SERIAL_MAX = 1, 2_958_465  # 1900-01-01 s/d 9999-12-31
EXCEL_EPOCH = "1899-12-30"

app = FastAPI(
    title="API Prediksi Limbah Harian",
    description="Prediksi berat limbah harian menggunakan Random Forest.",
    version="1.0.0",
)

_raw_origins = os.getenv("ALLOWED_ORIGINS", "").strip()
ALLOWED_ORIGINS = (
    [origin.strip().rstrip("/") for origin in _raw_origins.split(",") if origin.strip()]
    if _raw_origins
    else ["*"]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=ALLOWED_ORIGINS != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _read_csv(content: bytes) -> pd.DataFrame:
    """Baca CSV dengan deteksi delimiter otomatis dan fallback encoding."""
    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            return pd.read_csv(io.BytesIO(content), sep=None, engine="python", encoding=encoding)
        except UnicodeDecodeError as exc:
            last_error = exc
        except (pd.errors.ParserError, pd.errors.EmptyDataError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Gagal membaca file CSV: {exc}") from exc
    raise HTTPException(status_code=400, detail=f"Encoding file tidak didukung: {last_error}")


def _get_extension(filename: str | None) -> str:
    return os.path.splitext(filename or "")[1].strip().lower()


def _convert_excel_serial_dates(df: pd.DataFrame) -> pd.DataFrame:
    """
    Konversi kolom tanggal yang tersimpan sebagai nomor seri Excel (mis. 45292)
    menjadi datetime. Hanya dilakukan jika belum ada kolom datetime, nama kolom
    mengandung petunjuk tanggal, dan seluruh nilainya berada di rentang seri Excel.
    """
    if any(pd.api.types.is_datetime64_any_dtype(df[col]) for col in df.columns):
        return df

    for col in df.columns:
        name = str(col).strip().lower()
        series = df[col]
        if not any(hint in name for hint in DATE_NAME_HINTS):
            continue
        if not pd.api.types.is_numeric_dtype(series) or pd.api.types.is_bool_dtype(series):
            continue
        values = series.dropna()
        if values.empty or not values.between(EXCEL_SERIAL_MIN, EXCEL_SERIAL_MAX).all():
            continue
        df[col] = pd.to_datetime(series, unit="D", origin=EXCEL_EPOCH, errors="coerce")
    return df


def _normalize_excel_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Rapikan DataFrame hasil Excel agar siap masuk pipeline deteksi kolom & cleaning."""
    # Hapus baris & kolom yang seluruhnya kosong (umum pada sheet Excel)
    df = df.dropna(axis=0, how="all").dropna(axis=1, how="all").copy()
    if df.empty or len(df.columns) == 0:
        raise HTTPException(
            status_code=400, detail="Sheet pertama pada file Excel tidak berisi data."
        )

    df.columns = [str(col).strip() for col in df.columns]
    df = _convert_excel_serial_dates(df)
    return df.reset_index(drop=True)


def _read_excel(content: bytes, extension: str) -> pd.DataFrame:
    """Baca sheet pertama file Excel (.xlsx via openpyxl, .xls via xlrd)."""
    engine = EXCEL_ENGINES[extension]
    try:
        df = pd.read_excel(io.BytesIO(content), sheet_name=0, engine=engine)
    except ImportError as exc:
        logger.exception("Pustaka pembaca Excel '%s' belum terpasang", engine)
        raise HTTPException(
            status_code=500,
            detail=(
                f"Pustaka pembaca Excel ('{engine}') belum terpasang di server. "
                "Jalankan 'pip install -r requirements.txt' pada folder backend."
            ),
        ) from exc
    except Exception as exc:  # noqa: BLE001 - file rusak / format tidak sesuai ekstensi
        logger.warning("Gagal membaca file Excel (%s): %s", extension, exc)
        raise HTTPException(
            status_code=400,
            detail=(
                "Gagal membaca file Excel. Pastikan file tidak rusak, tidak diproteksi "
                f"kata sandi, dan isinya sesuai dengan ekstensi {extension}."
            ),
        ) from exc
    return _normalize_excel_frame(df)


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "message": "Server prediksi limbah berjalan normal."}


@app.post("/api/predict")
async def predict(
    file: UploadFile = File(
        ..., description="File CSV/Excel (.csv, .xlsx, .xls) berisi kolom tanggal dan berat limbah"
    ),
    forecast_days: int = Form(FORECAST_DEFAULT_DAYS),
    exclude_weekends: bool = Form(
        True, description="True: hanya Senin–Jumat (lag 5, bdate_range); False: Senin–Minggu (lag 7)"
    ),
    model_type: str = Form(
        DEFAULT_MODEL_TYPE, description="Model utama: 'random_forest' atau 'linear_regression'"
    ),
) -> dict:
    extension = _get_extension(file.filename)
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Format file tidak didukung. Hanya file .csv, .xlsx, atau .xls yang dapat diunggah.",
        )

    if not FORECAST_MIN_DAYS <= forecast_days <= FORECAST_MAX_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"Jumlah hari prediksi harus di antara {FORECAST_MIN_DAYS} dan {FORECAST_MAX_DAYS}.",
        )

    model_type = model_type.strip().lower()
    if model_type not in MODEL_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Pilihan model tidak valid. Gunakan salah satu: {', '.join(MODEL_TYPES)}.",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="File dataset kosong.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file melebihi batas 20 MB.")

    if extension == CSV_EXTENSION:
        df = _read_csv(content)
    else:
        # Parsing Excel relatif berat -> jalankan di threadpool
        df = await run_in_threadpool(_read_excel, content, extension)

    try:
        # Training model bersifat CPU-bound -> jalankan di threadpool
        return await run_in_threadpool(
            run_pipeline, df, forecast_days, exclude_weekends, model_type
        )
    except PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Gagal memproses prediksi")
        raise HTTPException(
            status_code=500, detail="Terjadi kesalahan internal saat memproses data."
        ) from exc
