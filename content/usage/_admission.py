"""同一トランザクションで取得した利用状況と予算から新規受付の可否を判定する。"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    """ユーザー別の上限と、運用側で設定するサービス全体の UTC 日次費用枠。"""

    daily_budget: int | None
    concurrent: int = 1
    per_minute: int = 10
    daily_requests: int = 100
    daily_scalars: int = 50_000


@dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    """予約分を含む各種集計。金額はサービス全体で統一された整数の最小単位。"""

    active: int
    recent_requests: int
    daily_requests: int
    daily_scalars: int
    settled_cost: int
    reserved_cost: int


@dataclass(frozen=True, slots=True)
class Admission:
    """許可時は code が None。呼び出し側が同一トランザクションで予約する。"""

    code: str | None
    reserve_cost: int = 0


def decide(
    limits: Limits,
    usage: Snapshot | None,
    *,
    scalars: int,
    maximum_cost: int | None,
) -> Admission:
    """重複と未確定を除外した新規要求だけを判定する。欠損値では実行を許可しない。"""
    # 入力不備や予算の欠落を無制限として扱わない。
    if type(scalars) is not int or scalars <= 0:
        raise ValueError("invalid scalar count")
    if usage is None or limits.daily_budget is None or maximum_cost is None:
        return Admission("TEMPORARILY_UNAVAILABLE")
    caps = (
        limits.concurrent,
        limits.per_minute,
        limits.daily_requests,
        limits.daily_scalars,
        limits.daily_budget,
    )
    counts = (
        usage.active,
        usage.recent_requests,
        usage.daily_requests,
        usage.daily_scalars,
        usage.settled_cost,
        usage.reserved_cost,
        maximum_cost,
    )
    if any(type(n) is not int or n < 0 for n in (*caps, *counts)):
        return Admission("TEMPORARILY_UNAVAILABLE")

    # 同一ユーザーの上限と、他のユーザーを含む費用枠を別々に確認する。
    if usage.active >= limits.concurrent:
        return Admission("BUSY")
    if usage.recent_requests >= limits.per_minute:
        return Admission("RATE_LIMIT")
    if (
        usage.daily_requests >= limits.daily_requests
        or usage.daily_scalars + scalars > limits.daily_scalars
    ):
        return Admission("DAILY_LIMIT")
    if usage.settled_cost + usage.reserved_cost + maximum_cost > limits.daily_budget:
        return Admission("SERVICE_BUDGET_EXCEEDED")

    return Admission(None, maximum_cost)
