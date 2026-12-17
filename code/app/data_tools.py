"""Read-only, parameterized tools over the supplied UC2 SQLite database."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any


class DataUnavailableError(RuntimeError):
    """Raised when the requested analysis is not supported by the pack."""

    def __init__(self, message: str, queries: list[str] | None = None):
        super().__init__(message)
        self.queries = queries or []


class SQLiteTools:
    METRICS = {
        "gross_sales",
        "discounts",
        "net_revenue",
        "net_cogs",
        "gross_margin_pct",
        "contribution_margin",
        "revenue_vs_target",
        "promotion_cost",
    }
    GROUP_COLUMNS = {"region": "r.name", "channel": "c.channel"}

    def __init__(self, database_path: Path):
        if not database_path.is_file():
            raise FileNotFoundError(f"SQLite data file not found: {database_path}")
        self.database_path = database_path

    def calculate(self, plan: dict[str, Any]) -> dict[str, Any]:
        metric = plan.get("metric")
        if metric not in self.METRICS:
            raise DataUnavailableError(f"Metric {metric!r} is not available in the approved catalog.")

        period = plan.get("resolved_period")
        if not isinstance(period, dict) or not period.get("start") or not period.get("end"):
            raise DataUnavailableError("A specific, supported reporting period is required.")
        start = self._iso_date(period["start"], "period start")
        end = self._iso_date(period["end"], "period end")
        if start > end:
            raise DataUnavailableError("The requested reporting period ends before it starts.")

        group_by = plan.get("group_by", [])
        if not isinstance(group_by, list) or any(
            not isinstance(item, str) or item not in self.GROUP_COLUMNS for item in group_by
        ):
            unsupported = ", ".join(str(item) for item in group_by)
            raise DataUnavailableError(
                f"The requested breakdown ({unsupported}) is not present in the supplied tables."
            )
        if len(set(group_by)) != len(group_by):
            raise DataUnavailableError("The same breakdown dimension was requested more than once.")
        if metric == "revenue_vs_target" and "channel" in group_by:
            raise DataUnavailableError(
                "Revenue targets are available by region and month, not by sales channel."
            )

        filters = self._normalize_filters(plan)
        if metric == "revenue_vs_target" and filters.get("channel"):
            raise DataUnavailableError(
                "Revenue targets are available by region and month, not by sales channel."
            )
        if metric == "revenue_vs_target" and (
            start.day != 1 or end != self._last_day_of_month(end)
        ):
            raise DataUnavailableError(
                "Revenue-versus-target analysis requires complete calendar months."
            )
        queries: list[str] = []
        with sqlite3.connect(
            f"file:{self.database_path.as_posix()}?mode=ro", uri=True, timeout=10
        ) as connection:
            connection.row_factory = sqlite3.Row
            regions_sql = "SELECT name FROM regions"
            available_regions = {
                row["name"].casefold()
                for row in connection.execute(regions_sql).fetchall()
            }
            queries.append(self._record_query(regions_sql, []))
            channels_sql = "SELECT DISTINCT channel FROM customers"
            available_channels = {
                row["channel"].casefold()
                for row in connection.execute(channels_sql).fetchall()
            }
            queries.append(self._record_query(channels_sql, []))
            if "region" in filters and filters["region"].casefold() not in available_regions:
                raise DataUnavailableError(
                    f"Region {filters['region']!r} is not present in the supplied data.",
                    queries,
                )
            if "channel" in filters and filters["channel"].casefold() not in available_channels:
                raise DataUnavailableError(
                    f"Channel {filters['channel']!r} is not present in the supplied data.",
                    queries,
                )
            range_sql = "SELECT MIN(order_date), MAX(order_date) FROM orders"
            available_start, available_end = connection.execute(
                range_sql
            ).fetchone()
            queries.append(self._record_query(range_sql, []))
            if start.isoformat() < available_start or end.isoformat() > available_end:
                raise DataUnavailableError(
                    f"Data is available only from {available_start} through {available_end}.",
                    queries,
                )

            base, query = self._fetch_order_components(
                connection, start.isoformat(), end.isoformat(), filters, group_by
            )
            queries.append(query)

            returns: dict[tuple[Any, ...], dict[str, float]] = {}
            if metric in {"net_revenue", "net_cogs", "gross_margin_pct",
                          "contribution_margin", "revenue_vs_target"}:
                returns, query = self._fetch_return_components(
                    connection, start.isoformat(), end.isoformat(), filters, group_by
                )
                queries.append(query)

            freight: dict[tuple[Any, ...], float] = {}
            if metric == "contribution_margin":
                freight, query = self._fetch_freight(
                    connection, start.isoformat(), end.isoformat(), filters, group_by
                )
                queries.append(query)

            targets: dict[tuple[Any, ...], float] = {}
            if metric == "revenue_vs_target":
                targets, query = self._fetch_targets(
                    connection, start.isoformat()[:7], end.isoformat()[:7], filters, group_by
                )
                queries.append(query)

            promo_rows: dict[tuple[Any, ...], float] = {}
            if metric == "promotion_cost":
                promo_rows, query = self._fetch_promotion_cost(
                    connection, start.isoformat(), end.isoformat(), filters, group_by
                )
                queries.append(query)

        keys = set(base) | set(returns) | set(freight) | set(targets) | set(promo_rows)
        if not keys:
            keys.add(())

        records: list[dict[str, Any]] = []
        for key in sorted(keys, key=lambda value: tuple(str(part) for part in value)):
            components = base.get(key, {})
            returned = returns.get(key, {})
            gross_sales = components.get("gross_sales", 0.0)
            discounts = components.get("discounts", 0.0)
            order_net_revenue = components.get("order_net_revenue", 0.0)
            net_revenue = order_net_revenue - returned.get("refunds", 0.0)
            net_cogs = components.get("cogs", 0.0) - returned.get("cogs_reversed", 0.0)
            gross_margin_pct = (100 * (net_revenue - net_cogs) / net_revenue
                                if net_revenue else None)
            contribution_margin = net_revenue - net_cogs - freight.get(key, 0.0)
            target = targets.get(key)

            if metric == "gross_sales":
                value = gross_sales
            elif metric == "discounts":
                value = discounts
            elif metric == "net_revenue":
                value = net_revenue
            elif metric == "net_cogs":
                value = net_cogs
            elif metric == "gross_margin_pct":
                value = gross_margin_pct
            elif metric == "contribution_margin":
                value = contribution_margin
            elif metric == "revenue_vs_target":
                if target is None:
                    raise DataUnavailableError(
                        "No target data exists for the requested period.", queries
                    )
                value = net_revenue - target
            else:
                value = promo_rows.get(key, 0.0)

            group = {name: key[index] for index, name in enumerate(group_by)}
            record: dict[str, Any] = {
                "group": group,
                "value": round(value, 2) if value is not None else None,
                "gross_sales": round(gross_sales, 2),
                "discounts": round(discounts, 2),
                "net_revenue": round(net_revenue, 2),
                "net_cogs": round(net_cogs, 2),
                "gross_margin_pct": round(gross_margin_pct, 2)
                if gross_margin_pct is not None else None,
            }
            if metric == "contribution_margin":
                record["freight_cost"] = round(freight.get(key, 0.0), 2)
                record["contribution_margin"] = round(contribution_margin, 2)
            if metric == "revenue_vs_target":
                record["revenue_target"] = round(target or 0.0, 2)
                record["variance_pct"] = (
                    round(100 * (net_revenue - (target or 0.0)) / target, 2)
                    if target else None
                )
            if metric == "promotion_cost":
                record["promotion_cost"] = round(promo_rows.get(key, 0.0), 2)
            records.append(record)

        citations = ["order_lines", "orders", "regions"]
        if "channel" in group_by or filters.get("channel"):
            citations.append("customers")
        if metric in {"net_revenue", "net_cogs", "gross_margin_pct",
                      "contribution_margin", "revenue_vs_target"}:
            citations.append("returns")
        if metric == "contribution_margin":
            citations.append("orders.freight_cost")
        if metric == "revenue_vs_target":
            citations.append("targets")
        if metric == "promotion_cost":
            citations.extend(["promotions", "docs/promo_briefs"])
        return {
            "metric": metric,
            "period": {"start": start.isoformat(), "end": end.isoformat(),
                       "label": period.get("label", "")},
            "records": records,
            "citations": sorted(set(citations)),
            "queries": queries,
        }

    def _normalize_filters(self, plan: dict[str, Any]) -> dict[str, str]:
        region = plan.get("region")
        channel = plan.get("channel")
        filters: dict[str, str] = {}
        if region:
            if not isinstance(region, str):
                raise DataUnavailableError("Region must be a name from the supplied data.")
            filters["region"] = region.strip()
        if channel:
            if not isinstance(channel, str):
                raise DataUnavailableError("Channel must be a name from the supplied data.")
            filters["channel"] = channel.strip()
        return filters

    def _fetch_order_components(self, connection: sqlite3.Connection, start: str, end: str,
                                filters: dict[str, str], group_by: list[str]
                                ) -> tuple[dict[tuple[Any, ...], dict[str, float]], str]:
        select_dims, group_clause = self._dimension_sql(group_by)
        where, params = self._filters_sql(filters)
        sql = (
            f"SELECT {select_dims + ', ' if select_dims else ''}"
            "SUM(ol.qty * ol.list_price) AS gross_sales, "
            "SUM(ol.discount_amount) AS discounts, "
            "SUM(ol.net_revenue) AS order_net_revenue, "
            "SUM(ol.cogs) AS cogs "
            "FROM order_lines ol JOIN orders o ON o.order_id = ol.order_id "
            "JOIN customers c ON c.customer_id = o.customer_id "
            "JOIN regions r ON r.region_id = o.region_id "
            "WHERE o.order_date >= ? AND o.order_date <= ?"
            f"{where}{group_clause}"
        )
        rows = connection.execute(sql, [start, end, *params]).fetchall()
        result = {}
        for row in rows:
            key = tuple(row[name] for name in group_by)
            result[key] = {name: float(row[name] or 0.0) for name in
                           ("gross_sales", "discounts", "order_net_revenue", "cogs")}
        return result, self._record_query(sql, [start, end, *params])

    def _fetch_return_components(self, connection: sqlite3.Connection, start: str, end: str,
                                 filters: dict[str, str], group_by: list[str]
                                 ) -> tuple[dict[tuple[Any, ...], dict[str, float]], str]:
        select_dims, group_clause = self._dimension_sql(group_by)
        where, params = self._filters_sql(filters)
        sql = (
            f"SELECT {select_dims + ', ' if select_dims else ''}"
            "SUM(ret.refund_amount) AS refunds, "
            "SUM(ret.cogs_reversed) AS cogs_reversed "
            "FROM returns ret JOIN orders o ON o.order_id = ret.order_id "
            "JOIN customers c ON c.customer_id = o.customer_id "
            "JOIN regions r ON r.region_id = o.region_id "
            "WHERE ret.return_date >= ? AND ret.return_date <= ?"
            f"{where}{group_clause}"
        )
        rows = connection.execute(sql, [start, end, *params]).fetchall()
        result = {}
        for row in rows:
            key = tuple(row[name] for name in group_by)
            result[key] = {name: float(row[name] or 0.0) for name in
                           ("refunds", "cogs_reversed")}
        return result, self._record_query(sql, [start, end, *params])

    def _fetch_freight(self, connection: sqlite3.Connection, start: str, end: str,
                       filters: dict[str, str], group_by: list[str]
                       ) -> tuple[dict[tuple[Any, ...], float], str]:
        select_dims, group_clause = self._dimension_sql(group_by)
        where, params = self._filters_sql(filters)
        sql = (
            f"SELECT {select_dims + ', ' if select_dims else ''}"
            "SUM(o.freight_cost) AS freight_cost "
            "FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
            "JOIN regions r ON r.region_id = o.region_id "
            "WHERE o.order_date >= ? AND o.order_date <= ?"
            f"{where}{group_clause}"
        )
        rows = connection.execute(sql, [start, end, *params]).fetchall()
        return {
            tuple(row[name] for name in group_by): float(row["freight_cost"] or 0.0)
            for row in rows
        }, self._record_query(sql, [start, end, *params])

    def _fetch_targets(self, connection: sqlite3.Connection, start_month: str,
                       end_month: str, filters: dict[str, str], group_by: list[str]
                       ) -> tuple[dict[tuple[Any, ...], float], str]:
        region_sql = "r.name" if "region" in group_by else None
        if group_by and not region_sql:
            raise DataUnavailableError("Targets can only be grouped by region.")
        where, params = self._filters_sql(filters)
        select_dims = f"{region_sql}, " if region_sql else ""
        group_clause = f" GROUP BY {region_sql}" if region_sql else ""
        sql = (
            f"SELECT {select_dims}SUM(t.revenue_target) AS revenue_target "
            "FROM targets t JOIN regions r ON r.region_id = t.region_id "
            "WHERE t.month >= ? AND t.month <= ?"
            f"{where}{group_clause}"
        )
        rows = connection.execute(sql, [start_month, end_month, *params]).fetchall()
        result = {}
        for row in rows:
            key = (row["region"],) if region_sql else ()
            result[key] = float(row["revenue_target"] or 0.0)
        return result, self._record_query(sql, [start_month, end_month, *params])

    def _fetch_promotion_cost(self, connection: sqlite3.Connection, start: str, end: str,
                              filters: dict[str, str], group_by: list[str]
                              ) -> tuple[dict[tuple[Any, ...], float], str]:
        select_dims, group_clause = self._dimension_sql(group_by)
        where, params = self._filters_sql(filters)
        sql = (
            f"SELECT {select_dims + ', ' if select_dims else ''}"
            "SUM(ol.qty * ol.list_price * p.discount_pct / 100.0) AS promotion_cost "
            "FROM promotions p JOIN orders o ON o.region_id = p.region_id "
            "AND o.order_date >= p.start_date AND o.order_date <= p.end_date "
            "JOIN order_lines ol ON ol.order_id = o.order_id "
            "JOIN customers c ON c.customer_id = o.customer_id "
            "JOIN regions r ON r.region_id = o.region_id "
            "WHERE o.order_date >= ? AND o.order_date <= ?"
            f"{where}{group_clause}"
        )
        rows = connection.execute(sql, [start, end, *params]).fetchall()
        result = {}
        for row in rows:
            key = tuple(row[name] for name in group_by)
            result[key] = float(row["promotion_cost"] or 0.0)
        return result, self._record_query(sql, [start, end, *params])

    def _dimension_sql(self, group_by: list[str]) -> tuple[str, str]:
        selected = [f"{self.GROUP_COLUMNS[name]} AS {name}" for name in group_by]
        select_dims = ", ".join(selected)
        group_clause = (
            " GROUP BY " + ", ".join(self.GROUP_COLUMNS[name] for name in group_by)
            if group_by else ""
        )
        return select_dims, group_clause

    @staticmethod
    def _filters_sql(filters: dict[str, str]) -> tuple[str, list[str]]:
        clauses = []
        params = []
        if "region" in filters:
            clauses.append(" AND lower(r.name) = lower(?)")
            params.append(filters["region"])
        if "channel" in filters:
            clauses.append(" AND lower(c.channel) = lower(?)")
            params.append(filters["channel"])
        return "".join(clauses), params

    @staticmethod
    def _record_query(sql: str, params: list[Any]) -> str:
        return f"{sql} -- params: {params!r}"

    @staticmethod
    def _iso_date(value: Any, label: str) -> date:
        if not isinstance(value, str):
            raise DataUnavailableError(f"{label} must use YYYY-MM-DD format.")
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            raise DataUnavailableError(f"{label} must use YYYY-MM-DD format.") from error

    @staticmethod
    def _last_day_of_month(value: date) -> date:
        if value.month == 12:
            return date(value.year, 12, 31)
        return date(value.year, value.month + 1, 1) - timedelta(days=1)
