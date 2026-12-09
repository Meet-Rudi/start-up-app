"""
MEET_RUDI platform cockpit — read-only views of AWS: Lambda metrics, quotas, stacks, AWS spend,
SES's sending quota and the Training Arena's state (cockpit.md E4, F1, H3, J2, L2, L3).

The cockpit runs as the console-made legacy role meetrudi-lambda-runner, which may read and write
the data bucket and send mail, but cannot yet read CloudWatch, Cost Explorer, CloudFormation,
Lambda settings or the arena's bucket. The read-only statements for those are in
infra/iam/meetrudi-lambda-runner.cockpit-add.json (USER-TODO #7). Until they are added, each view
here answers {"available": false, "needs": ...} and its card says what it waits for; nothing else
on the page breaks.

Cost Explorer charges per request, so its answer is cached in the data bucket for six hours.
"""

from __future__ import annotations

import contextlib
import datetime
import json
from typing import Any

from rudi_platform.naming import platform_s3_key

NEEDS = "USER-TODO #7: read-only permissions for the cockpit"
SES_NEEDS = "USER-TODO #11: the cockpit may not read SES's sending quota"
WATCHED = [
    ("meetrudi-wa-processor", "WhatsApp replies"),
    ("meetrudi-wa-reengage", "Proactive messages"),
    ("meetrudi-wa-webhook", "WhatsApp webhook"),
    ("meetrudi-call-ws", "Calls"),
    ("meetrudi-tester-api", "Tester console"),
    ("meetrudi-engine-turn", "Arena door"),
    ("meetrudi-internal-prod-prospect-intake", "Request form"),
]
ARENA_BUCKET = "meetrudi-arena-data-949753869755"
CE_CACHE_KEY = platform_s3_key("cockpit", "cache", "aws-costs.json")


def _denied(err: Exception) -> bool:
    code = ""
    response = getattr(err, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
    return (
        "AccessDenied" in code
        or "AccessDenied" in type(err).__name__
        or "UnauthorizedOperation" in code
        or code == "403"
    )


def _unavailable(err: Exception) -> dict[str, Any]:
    if _denied(err):
        return {"available": False, "needs": NEEDS}
    print(f"awsreads.failed error={type(err).__name__}")
    return {"available": False, "needs": "", "error": type(err).__name__}


class AwsReads:
    def __init__(self, client_factory: Any, docs: Any, clock: Any = None) -> None:
        self.client = client_factory
        self.docs = docs
        self.clock = clock or (lambda: datetime.datetime.now(datetime.UTC))

    # ------------------------------------------------------------------ CloudWatch
    def lambda_figures(self, hours: int = 24) -> dict[str, Any]:
        """Per watched function: invocations, errors, throttles, slowest 5% over `hours`."""
        end = self.clock()
        start = end - datetime.timedelta(hours=hours)
        queries = []
        for i, (fn, _) in enumerate(WATCHED):
            dims = [{"Name": "FunctionName", "Value": fn}]
            for metric, stat, tag in (
                ("Invocations", "Sum", "inv"),
                ("Errors", "Sum", "err"),
                ("Throttles", "Sum", "thr"),
                ("Duration", "p95", "p95"),
            ):
                queries.append(
                    {
                        "Id": f"{tag}{i}",
                        "MetricStat": {
                            "Metric": {
                                "Namespace": "AWS/Lambda",
                                "MetricName": metric,
                                "Dimensions": dims,
                            },
                            "Period": hours * 3600,
                            "Stat": stat,
                        },
                        "ReturnData": True,
                    }
                )
        try:
            cw = self.client("cloudwatch")
            resp = cw.get_metric_data(
                MetricDataQueries=queries, StartTime=start, EndTime=end
            )
        except Exception as e:  # noqa: BLE001
            return _unavailable(e)
        vals = {
            r["Id"]: (r.get("Values") or [0])[0]
            for r in resp.get("MetricDataResults", [])
        }
        rows = []
        for i, (fn, label) in enumerate(WATCHED):
            inv = int(vals.get(f"inv{i}", 0) or 0)
            err = int(vals.get(f"err{i}", 0) or 0)
            rows.append(
                {
                    "function": fn,
                    "label": label,
                    "invocations": inv,
                    "errors": err,
                    "throttles": int(vals.get(f"thr{i}", 0) or 0),
                    "p95_ms": round(float(vals.get(f"p95{i}", 0) or 0)),
                    "error_rate": round(err / inv * 100, 2) if inv else 0.0,
                }
            )
        return {"available": True, "hours": hours, "functions": rows}

    def daily_invocations(self, fn: str, days: int = 30) -> dict[str, Any]:
        end = self.clock()
        start = end - datetime.timedelta(days=days)
        try:
            cw = self.client("cloudwatch")
            resp = cw.get_metric_data(
                MetricDataQueries=[
                    {
                        "Id": "d",
                        "ReturnData": True,
                        "MetricStat": {
                            "Metric": {
                                "Namespace": "AWS/Lambda",
                                "MetricName": "Invocations",
                                "Dimensions": [{"Name": "FunctionName", "Value": fn}],
                            },
                            "Period": 86400,
                            "Stat": "Sum",
                        },
                    }
                ],
                StartTime=start,
                EndTime=end,
            )
        except Exception as e:  # noqa: BLE001
            return _unavailable(e)
        r = (resp.get("MetricDataResults") or [{}])[0]
        pairs = sorted(zip(r.get("Timestamps", []), r.get("Values", [])))
        return {
            "available": True,
            "days": [
                t.date().isoformat() if hasattr(t, "date") else str(t)[:10]
                for t, _ in pairs
            ],
            "values": [int(v) for _, v in pairs],
        }

    # ------------------------------------------------------------------ quotas and stacks
    def quotas(self) -> dict[str, Any]:
        try:
            limits = (
                self.client("lambda").get_account_settings().get("AccountLimit", {})
            )
        except Exception as e:  # noqa: BLE001
            return _unavailable(e)
        return {
            "available": True,
            "lambda_concurrency": limits.get("ConcurrentExecutions"),
            "lambda_unreserved": limits.get("UnreservedConcurrentExecutions"),
        }

    def concurrency_peak(self, hours: int = 24) -> dict[str, Any]:
        """The account's most Lambda runs at once over `hours` (AWS/Lambda ConcurrentExecutions,
        account-wide, the 5-minute maxima's maximum)."""
        end = self.clock()
        try:
            resp = self.client("cloudwatch").get_metric_data(
                MetricDataQueries=[
                    {
                        "Id": "peak",
                        "ReturnData": True,
                        "MetricStat": {
                            "Metric": {
                                "Namespace": "AWS/Lambda",
                                "MetricName": "ConcurrentExecutions",
                            },
                            "Period": 300,
                            "Stat": "Maximum",
                        },
                    }
                ],
                StartTime=end - datetime.timedelta(hours=hours),
                EndTime=end,
            )
        except Exception as e:  # noqa: BLE001
            return _unavailable(e)
        values = (resp.get("MetricDataResults") or [{}])[0].get("Values") or [0]
        return {"available": True, "hours": hours, "peak": int(max(values))}

    def send_quota(self) -> dict[str, Any]:
        """SES in eu-central-1: e-mails allowed and sent in the last 24 hours, and per second."""
        try:
            q = self.client("ses").get_send_quota()
        except Exception as e:  # noqa: BLE001
            out = _unavailable(e)
            if out.get("needs"):
                out["needs"] = SES_NEEDS
            return out
        return {
            "available": True,
            "max_24h": q.get("Max24HourSend"),
            "sent": q.get("SentLast24Hours"),
            "max_rate": q.get("MaxSendRate"),
        }

    def stacks(self) -> dict[str, Any]:
        try:
            cf = self.client("cloudformation")
            out, token = [], None
            while True:
                resp = cf.describe_stacks(**({"NextToken": token} if token else {}))
                for s in resp.get("Stacks", []):
                    if not s["StackName"].startswith("meetrudi"):
                        continue
                    params = {
                        p["ParameterKey"]: p.get("ParameterValue", "")
                        for p in s.get("Parameters", []) or []
                    }
                    when = s.get("LastUpdatedTime") or s.get("CreationTime")
                    out.append(
                        {
                            "name": s["StackName"],
                            "status": s.get("StackStatus", ""),
                            "updated": when.isoformat()
                            if hasattr(when, "isoformat")
                            else str(when or ""),
                            "release": params.get("Release", ""),
                        }
                    )
                token = resp.get("NextToken")
                if not token:
                    break
        except Exception as e:  # noqa: BLE001
            return _unavailable(e)
        return {"available": True, "stacks": sorted(out, key=lambda s: s["name"])}

    # ------------------------------------------------------------------ AWS spend
    def aws_costs(self) -> dict[str, Any]:
        """This month's and last month's AWS spend by service (Cost Explorer, cached 6 h)."""
        now = self.clock()
        try:
            cached = self.docs.read(CE_CACHE_KEY)
        except Exception:  # noqa: BLE001
            cached = None
        if (
            cached
            and cached.get("fetched_at", "")
            > (now - datetime.timedelta(hours=6)).isoformat()
        ):
            return cached
        first = now.date().replace(day=1)
        prev = (first - datetime.timedelta(days=1)).replace(day=1)
        try:
            ce = self.client("ce", region="us-east-1")
            resp = ce.get_cost_and_usage(
                TimePeriod={
                    "Start": prev.isoformat(),
                    "End": (now.date() + datetime.timedelta(days=1)).isoformat(),
                },
                Granularity="MONTHLY",
                Metrics=["UnblendedCost"],
                GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
            )
        except Exception as e:  # noqa: BLE001
            return _unavailable(e)
        months = []
        for r in resp.get("ResultsByTime", []):
            groups = []
            for g in r.get("Groups", []):
                amount = float(g["Metrics"]["UnblendedCost"]["Amount"])
                if amount >= 0.005:
                    groups.append({"service": g["Keys"][0], "usd": round(amount, 2)})
            groups.sort(key=lambda g: -g["usd"])
            months.append(
                {
                    "month": r["TimePeriod"]["Start"][:7],
                    "services": groups,
                    "usd": round(sum(g["usd"] for g in groups), 2),
                }
            )
        out = {
            "available": True,
            "fetched_at": now.isoformat(),
            "months": months,
            "currency": "USD",
        }
        with contextlib.suppress(Exception):  # the cache is a saving, never needed
            self.docs.put(CE_CACHE_KEY, out)
        return out

    # ------------------------------------------------------------------ Training Arena
    def arena(self) -> dict[str, Any]:
        s3 = self.client("s3")
        try:
            sw = json.loads(
                s3.get_object(Bucket=ARENA_BUCKET, Key="runtime/switch.json")[
                    "Body"
                ].read()
            )
            resp = s3.list_objects_v2(
                Bucket=ARENA_BUCKET, Prefix="batches/", Delimiter="/", MaxKeys=1000
            )
        except Exception as e:  # noqa: BLE001
            if "NoSuchKey" in type(e).__name__:
                sw, resp = {}, {"CommonPrefixes": []}
            else:
                return _unavailable(e)
        ids = sorted(
            (p["Prefix"].split("/")[1] for p in resp.get("CommonPrefixes", [])),
            reverse=True,
        )
        last = None
        if ids:
            try:
                m = json.loads(
                    s3.get_object(
                        Bucket=ARENA_BUCKET, Key=f"batches/{ids[0]}/manifest.json"
                    )["Body"].read()
                )
                last = {
                    "id": ids[0],
                    "status": m.get("status", ""),
                    "submitted_at": m.get("submitted_at", ""),
                    "cases": m.get("total_cases") or m.get("cases") or "",
                    "title": str(m.get("title") or m.get("name") or "")[:80],
                }
            except Exception:  # noqa: BLE001
                last = {"id": ids[0]}
        at = sw.get("at")
        return {
            "available": True,
            "on": bool(sw.get("on", True)),
            "switched_at": datetime.datetime.fromtimestamp(at, datetime.UTC).isoformat()
            if isinstance(at, (int, float))
            else "",
            "batches": len(ids),
            "last": last,
        }
