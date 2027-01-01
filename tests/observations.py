"""Builder of CWA observation batches, importing only the CWA client.

``tests/scenarios/gate_builders.py`` runs against the ``shiro_mlops`` of another commit, so what it
imports must need little of the package; ``tests/helpers.py`` needs most of it.
"""

from datetime import datetime

import pandas as pd

from shiro_mlops.data.cwa_client import (
    DEFAULT_CWA_LOCATIONS,
    CWAObservationBatch,
    CWAStationObservation,
)

# 測試資料視為在每個測試的 as_of 之前就已抓到；要模擬晚到的列，傳入較晚的抓取時刻。
FIXTURE_FETCHED_AT = datetime(2000, 1, 1)


def canonical_observation_batch(
    frame: pd.DataFrame, *, fetched_at: datetime = FIXTURE_FETCHED_AT
) -> CWAObservationBatch:
    """Build canonical observations from fixture rows with an explicit allowed location."""
    locations = {location.alias: location for location in DEFAULT_CWA_LOCATIONS.values()}
    observations = []
    for row in frame.itertuples():
        location = locations[row.location]
        observations.append(
            CWAStationObservation(
                observed_at=pd.Timestamp(row.datetime),
                station_id=location.station_id,
                station_name=location.alias,
                town_code=location.geocode,
                temperature_c=float(row.temperature) if pd.notna(row.temperature) else None,
                relative_humidity_pct=(
                    float(row.relative_humidity) if pd.notna(row.relative_humidity) else None
                ),
                air_pressure_hpa=None,
                precipitation_mm=None,
                wind_speed_m_s=None,
                wind_direction_deg=None,
            )
        )
    return CWAObservationBatch(
        fetched_at=fetched_at,
        missing_station_ids=(),
        raw_payload={"fixture": "canonical_observation_batch"},
        observations=tuple(observations),
    )
