"""Load-curve field names the data layer can read without the contract scorers.

``contracts.output_contracts`` imports sklearn; the repository and the Forecast View
import ``data.issued_forecast`` and must stay free of that.
"""

PREDICTION_COL = "predicted_load_mw"
