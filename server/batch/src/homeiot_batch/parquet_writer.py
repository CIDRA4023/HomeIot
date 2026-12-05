"""InfluxDBから変換した行をParquetへ書き出す。"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Sequence

import pyarrow as pa
import pyarrow.parquet as pq

from .config import Config
from .transform import Row

COLUMN_NAMES = (
    "ts_utc",
    "ts_jst",
    "source",
    "instant_power_w",
    "energy_import_kwh",
    "energy_export_kwh",
    "ingested_at",
)


def _build_schema(tz: str) -> pa.Schema:
    return pa.schema(
        [
            ("ts_utc", pa.timestamp("us", tz="UTC")),
            ("ts_jst", pa.timestamp("us", tz=tz)),
            ("source", pa.string()),
            ("instant_power_w", pa.float64()),
            ("energy_import_kwh", pa.float64()),
            ("energy_export_kwh", pa.float64()),
            ("ingested_at", pa.timestamp("us", tz="UTC")),
        ]
    )


def _write_table(
    path: Path, schema: pa.Schema, rows: Sequence[Row], config: Config
) -> None:
    table = pa.Table.from_pylist(
        [dict(zip(COLUMN_NAMES, row)) for row in rows],
        schema=schema,
    )
    pq.write_table(
        table,
        path,
        compression=config.parquet_compression,
        row_group_size=config.parquet_row_group_size,
    )


def write_parquet_dataset(
    config: Config, target_date: date, rows: Sequence[Row]
) -> Path:
    if not rows:
        raise ValueError(
            f"測定データがないためパーティションを更新できません: {target_date}"
        )

    dataset_dir = Path(config.parquet_base_dir) / "raw_meter_readings"
    partition_dir = dataset_dir / f"dt={target_date.isoformat()}"
    output_file = partition_dir / "part-0000.parquet"
    if any(part != output_file for part in partition_dir.glob("*.parquet")):
        raise ValueError(
            f"複数ファイルのパーティションを上書きできません: {partition_dir}"
        )

    dataset_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".parquet-", dir=dataset_dir) as staging:
        staged_partition = Path(staging) / partition_dir.name
        staged_partition.mkdir()
        staged_file = staged_partition / output_file.name
        _write_table(staged_file, _build_schema(config.tz), rows, config)
        if pq.read_metadata(staged_file).num_rows != len(rows):
            raise ValueError(f"Parquet の行数が一致しません: {target_date}")
        if partition_dir.exists():
            os.replace(staged_file, output_file)
        else:
            os.replace(staged_partition, partition_dir)
    return partition_dir
