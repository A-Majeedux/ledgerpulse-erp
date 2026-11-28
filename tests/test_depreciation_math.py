"""
The depreciation arithmetic, on its own - no database, no screens.

These are the numbers the owner asked to be able to argue with: straight line,
reducing balance, units of production, a first month charged only for the days
the asset was actually in service, and land that is never written down.
"""

import unittest
from datetime import date
from decimal import Decimal

from accounting.depreciation import (
    METHOD_REDUCING_BALANCE, METHOD_STRAIGHT_LINE, METHOD_UNITS_OF_PRODUCTION, METHODS,
    charge_for_period, days_in_service, describe_rule, month_period, normalise_method,
)


def charge(method, **kwargs):
    return charge_for_period(method, **kwargs)["charge"]


class _StraightLine(unittest.TestCase):
    def test_a_full_month_is_cost_over_the_life(self):
        # 1,200,000 over 10 years = 120 months = 10,000 a month.
        self.assertEqual(
            charge(METHOD_STRAIGHT_LINE, cost=1200000, accumulated=0, life_years=10,
                   period_days=30, days_in_period=30),
            Decimal("10000.00"))

    def test_the_scrap_value_is_never_written_down(self):
        # 1,200,000 with 120,000 scrap -> 1,080,000 over 120 months = 9,000.
        self.assertEqual(
            charge(METHOD_STRAIGHT_LINE, cost=1200000, accumulated=0, residual=120000,
                   life_years=10, period_days=30, days_in_period=30),
            Decimal("9000.00"))

    def test_the_last_month_cannot_pass_the_scrap_value(self):
        # One rupee left above scrap: the charge is that rupee, not 9,000.
        figures = charge_for_period(
            METHOD_STRAIGHT_LINE, cost=1200000, accumulated=1079999, residual=120000,
            life_years=10, period_days=30, days_in_period=30)
        self.assertEqual(figures["charge"], Decimal("1.00"))
        self.assertEqual(figures["book_value_after"], Decimal("120000.00"))

    def test_an_asset_at_its_scrap_value_is_charged_nothing(self):
        figures = charge_for_period(
            METHOD_STRAIGHT_LINE, cost=1200000, accumulated=1080000, residual=120000,
            life_years=10, period_days=30, days_in_period=30)
        self.assertEqual(figures["charge"], Decimal("0.00"))
        self.assertIn("residual", figures["note"].lower())


class _FirstMonthIsProRated(unittest.TestCase):
    def test_days_in_service_decides_the_first_charge(self):
        # Bought on the 16th of a 30-day month: 15 days, so half the month.
        start, end = date(2026, 11, 1), date(2026, 11, 30)
        service = days_in_service(date(2026, 11, 16), start, end)
        self.assertEqual(service, 15)
        self.assertEqual(
            charge(METHOD_STRAIGHT_LINE, cost=1200000, accumulated=0, life_years=10,
                   period_days=service, days_in_period=30),
            Decimal("5000.00"))

    def test_an_asset_bought_after_the_month_is_not_charged(self):
        start, end = date(2026, 10, 1), date(2026, 10, 31)
        self.assertEqual(days_in_service(date(2026, 11, 2), start, end), 0)

    def test_an_asset_bought_before_the_month_gets_the_whole_month(self):
        start, end = date(2026, 11, 1), date(2026, 11, 30)
        self.assertEqual(days_in_service(date(2024, 5, 9), start, end), 30)

    def test_a_month_that_starts_and_ends_on_the_same_day_is_one_day(self):
        self.assertEqual(days_in_service(date(2026, 11, 14), date(2026, 11, 14),
                                         date(2026, 11, 14)), 1)


class _ReducingBalance(unittest.TestCase):
    def test_the_charge_comes_off_what_is_left_not_the_cost(self):
        # 100,000 at 20% a year: 100,000 x 20% / 12 = 1,666.67 in month one.
        first = charge(METHOD_REDUCING_BALANCE, cost=100000, accumulated=0, rate=20,
                       period_days=31, days_in_period=31)
        self.assertEqual(first, Decimal("1666.67"))
        # Month two is 20% of 98,333.33, so it is smaller - the whole point.
        cumulative = Decimal("1666.67")
        second = charge(METHOD_REDUCING_BALANCE, cost=100000, accumulated=cumulative, rate=20,
                        period_days=30, days_in_period=30)
        self.assertEqual(second, Decimal("1638.89"))
        self.assertLess(second, first)

    def test_it_never_runs_below_the_scrap_value(self):
        # One rupee left between the books and the scrap value: only that rupee.
        figures = charge_for_period(METHOD_REDUCING_BALANCE, cost=100000, accumulated=95999,
                                    residual=4000, rate=20, period_days=30, days_in_period=30)
        self.assertEqual(figures["charge"], Decimal("1.00"))
        self.assertEqual(figures["book_value_after"], Decimal("4000.00"))


class _UnitsOfProduction(unittest.TestCase):
    def test_the_charge_follows_the_output(self):
        # 900,000 of depreciable cost over 100,000 units = 9 a unit.
        self.assertEqual(
            charge(METHOD_UNITS_OF_PRODUCTION, cost=900000, accumulated=0, units=4000,
                   total_units=100000),
            Decimal("36000.00"))

    def test_no_output_means_no_charge_this_month(self):
        figures = charge_for_period(METHOD_UNITS_OF_PRODUCTION, cost=900000, accumulated=0,
                                    units=0, total_units=100000)
        self.assertEqual(figures["charge"], Decimal("0.00"))
        self.assertIn("output", figures["note"].lower())

    def test_an_asset_with_no_expected_output_says_so(self):
        figures = charge_for_period(METHOD_UNITS_OF_PRODUCTION, cost=900000, accumulated=0,
                                    units=100)
        self.assertEqual(figures["charge"], Decimal("0.00"))
        self.assertIn("expected output", figures["note"].lower())


class _Refusals(unittest.TestCase):
    def test_land_is_charged_nothing_at_all(self):
        figures = charge_for_period(None, cost=5000000, accumulated=0)
        self.assertEqual(figures["charge"], Decimal("0.00"))
        self.assertEqual(figures["book_value_after"], Decimal("5000000.00"))

    def test_a_method_without_its_number_charges_nothing(self):
        for method, kwargs in ((METHOD_STRAIGHT_LINE, {"life_years": None}),
                               (METHOD_REDUCING_BALANCE, {"rate": None}),
                               (METHOD_UNITS_OF_PRODUCTION, {"total_units": None})):
            with self.subTest(method=method):
                self.assertEqual(charge(method, cost=100000, accumulated=0, **kwargs),
                                 Decimal("0.00"))

    def test_the_method_name_can_be_written_the_way_people_write_it(self):
        self.assertEqual(normalise_method("straight line"), METHOD_STRAIGHT_LINE)
        self.assertEqual(normalise_method("Straight-line"), METHOD_STRAIGHT_LINE)
        self.assertEqual(normalise_method("reducing balance"), METHOD_REDUCING_BALANCE)
        self.assertEqual(normalise_method("UOP"), METHOD_UNITS_OF_PRODUCTION)
        self.assertIsNone(normalise_method("none"))
        self.assertIsNone(normalise_method(""))
        with self.assertRaises(ValueError):
            normalise_method("sum of the years' digits")

    def test_the_three_methods_are_the_three_asked_for(self):
        self.assertEqual(METHODS, ["Straight line", "Reducing balance", "Units of production"])


class _Describing(unittest.TestCase):
    def test_a_rule_reads_back_as_a_sentence(self):
        self.assertEqual(
            describe_rule({"is_fixed_asset": True, "depreciable": True,
                           "depreciation_method": METHOD_STRAIGHT_LINE,
                           "depreciation_life_years": Decimal("10.00")}),
            "Straight line over 10 years")
        self.assertEqual(
            describe_rule({"is_fixed_asset": True, "depreciable": True,
                           "depreciation_method": METHOD_REDUCING_BALANCE,
                           "depreciation_rate": Decimal("15.000")}),
            "Reducing balance at 15% a year")

    def test_land_reads_as_not_depreciated(self):
        self.assertEqual(
            describe_rule({"is_fixed_asset": True, "depreciable": False}),
            "Not depreciated.")


class _Periods(unittest.TestCase):
    def test_a_month_is_its_real_length(self):
        self.assertEqual(month_period(2026, 2), (date(2026, 2, 1), date(2026, 2, 28)))
        self.assertEqual(month_period(2028, 2), (date(2028, 2, 1), date(2028, 2, 29)))
        self.assertEqual(month_period(2026, 11), (date(2026, 11, 1), date(2026, 11, 30)))


if __name__ == "__main__":
    unittest.main()
