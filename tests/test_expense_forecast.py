import unittest

from expense_forecast import forecast_monthly_spending


class ExpenseForecastTests(unittest.TestCase):
    def test_forecasts_linear_trend_for_selected_number_of_months(self) -> None:
        forecast = forecast_monthly_spending(
            [
                {"month": "2025-03", "total": 300},
                {"month": "2025-01", "total": 100},
                {"month": "2025-02", "total": 200},
            ],
            2,
        )

        self.assertEqual(forecast["Month"].tolist(), ["2025-04", "2025-05"])
        self.assertEqual(
            forecast["Predicted Spend"].tolist(), [400.0, 500.0]
        )

    def test_single_month_history_keeps_forecast_flat(self) -> None:
        forecast = forecast_monthly_spending(
            [{"month": "2025-06", "total": 275}], 2
        )

        self.assertEqual(forecast["Month"].tolist(), ["2025-07", "2025-08"])
        self.assertEqual(
            forecast["Predicted Spend"].tolist(), [275.0, 275.0]
        )

    def test_missing_history_months_are_treated_as_zero(self) -> None:
        forecast = forecast_monthly_spending(
            [
                {"month": "2025-01", "total": 100},
                {"month": "2025-03", "total": 300},
            ],
            1,
        )

        self.assertEqual(
            forecast["Predicted Spend"].tolist(), [333.33]
        )

    def test_forecasts_never_return_negative_spend(self) -> None:
        forecast = forecast_monthly_spending(
            [
                {"month": "2025-01", "total": 100},
                {"month": "2025-02", "total": 0},
            ],
            3,
        )

        self.assertEqual(
            forecast["Predicted Spend"].tolist(), [0.0, 0.0, 0.0]
        )

    def test_rejects_out_of_range_forecast_horizon(self) -> None:
        with self.assertRaises(ValueError):
            forecast_monthly_spending(
                [{"month": "2025-06", "total": 275}], 13
            )


if __name__ == "__main__":
    unittest.main()
