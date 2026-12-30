"""Three-argument SDK migrations. The oracle and edited source are independent."""
from dataclasses import dataclass, replace
from typing import Callable

from ..programs import case, function


@dataclass(frozen=True)
class Upgrade:
    name: str
    brief: str
    old: str
    new: str
    # Each expression is a literal source template over three pure arguments.
    replacement: str
    oracle: Callable[[int, int, int], tuple[int, int]]


UPGRADES = (
    Upgrade("timer", "alarm(start_ms, delay_s, early_ms) becomes wake(at_ms, start_ms). "
            "Wake early_ms before the delayed time, in milliseconds.",
            "alarm", "wake", "{a} + {b} * 1000 - {c}, {a}",
            lambda start, delay, early: (start - early + 1000 * delay, start)),
    Upgrade("transfer_fee", "charge(balance, amount, fee) becomes post(delta, remaining). "
            "The amount and the fee are both debits. Delta is the signed balance change.",
            "charge", "post", "-{b} - {c}, {a} - {b} - {c}",
            lambda balance, amount, fee: (-(fee + amount), balance - (fee + amount))),
    Upgrade("tiered", "quota(used, reserved, free) becomes allocate(total, unreserved). "
            "The three buckets partition total. Only the reserved bucket is reserved.",
            "quota", "allocate", "{a} + {b} + {c}, {a} + {c}",
            lambda used, reserved, free: (reserved + used + free, free + used)),
    Upgrade("bidirectional", "displace(east, west, north) becomes polar(northwest, northeast). "
            "The new signed components are north plus net west and north plus net east respectively.",
            "displace", "polar", "{c} + {b} - {a}, {c} + {a} - {b}",
            lambda east, west, north: (north - (east - west), north + (east - west))),
    Upgrade("distance_span", "path(start, stop, origin) becomes section_at(length, offset). "
            "Stop is inclusive. Use signed forward length and measure start relative to origin.",
            "path", "section_at", "{b} - {a} + 1, {a} - {c}",
            lambda start, stop, origin: (1 + stop - start, start - origin)),
    Upgrade("rolling", "series(base, stride, index) becomes pair_at(current, previous). "
            "Index is one-based. The first value is base. Continue the arithmetic progression "
            "backwards for nonpositive indices.",
            "series", "pair_at", "{a} + {b} * ({c} - 1), {a} + {b} * ({c} - 2)",
            lambda base, stride, index: (base + index * stride - stride, base + index * stride - 2 * stride)),
    Upgrade("seats", "seat(row, column, width) becomes locate(slot, width). "
            "Row and column are one-based. Slot is zero-based, laid out row by row from left to right.",
            "seat", "locate", "({a} - 1) * {c} + {b} - 1, {c}",
            lambda row, column, width: (row * width - width + column - 1, width)),
    Upgrade("margin", "padding(left, width, right) becomes gutters(total, imbalance). "
            "Total includes both pads. Imbalance is right minus left.",
            "padding", "gutters", "{a} + {b} + {c}, {c} - {a}",
            lambda left, width, right: (width + (right + left), right - left)),
    Upgrade("invoicing", "bill(price_cents, units, rebate_dollars) becomes receipt(net_cents, gross_cents). "
            "Gross is before the single rebate for the whole invoice.",
            "bill", "receipt", "{a} * {b} - 100 * {c}, {a} * {b}",
            lambda price, units, rebate: (units * price - rebate * 100, units * price)),
    Upgrade("clip", "trim(total, front, back) becomes cut(end_inclusive, count). "
            "Start with total items indexed from zero and remove front and back items at each end.",
            "trim", "cut", "{a} - 1 - {c}, {a} - {b} - {c}",
            lambda total, front, back: (total - back - 1, total - (back + front))),
    Upgrade("reverse_window", "slice_from(size, start, count) becomes span_rev(first, last). "
            "Reverse the zero-based index space, with the original final index at zero. "
            "Report the reversed slice's inclusive indices in ascending traversal order.",
            "slice_from", "span_rev", "{a} - {b} - {c}, {a} - {b} - 1",
            lambda size, start, count: (size - (start + count), size - 1 - start)),
    Upgrade("checkpoint", "clock_at(hour, minute, offset_minutes) becomes utc(seconds, local_minutes). "
            "Local time is UTC plus offset. Both outputs are measured from midnight without wrapping.",
            "clock_at", "utc", "({a} * 60 + {b} - {c}) * 60, {a} * 60 + {b}",
            lambda hour, minute, offset: (hour * 3600 + 60 * (minute - offset), minute + 60 * hour)),
)


REGIONS = (("north", 0, 1), ("south", 3, 3), ("west", -2, -2))


def _client(lang, upgrade, *, updated):
    blocks = []
    for j, (name, _, _) in enumerate(REGIONS):
        terms = []
        for i in range(4 * j, 4 * j + 4):
            values = [f"mix(n, {i + 2}) - {3*i}", f"{i+2} * (n + 4) - {i}", f"{i} - mix(3, n)"]
            a, b, c = values[i % 3:] + values[:i % 3]
            if updated:
                args = upgrade.replacement.format(a=f"({a})", b=f"({b})", c=f"({c})")
                terms.append(f"{upgrade.new}({args})")
            else:
                terms.append(f"{upgrade.old}({a}, {b}, {c})")
        body = "(\n        " + "\n        + ".join(terms) + "\n    )"
        blocks.append(function(lang, name, ["n"], body))
    blocks.append(function(lang, "run", ["n"], "north(n) + 3 * south(n + 3) - 2 * west(n - 2)"))
    return "\n".join(blocks)


def _expected(n, oracle):
    total = 0
    for i in range(12):
        _, offset, weight = REGIONS[i // 4]
        x = n + offset
        values = (2*x + 2 - 2*i, (x + 4)*(i + 2) - i, i - x - 6)
        left, right = oracle(*(values[i % 3:] + values[:i % 3]))
        total += weight * (17*left - 23*right + (left + 10**9) % 1009 * ((right + 10**9) % 1013))
    return total


def clients(lang):
    for upgrade in UPGRADES:
        # All arguments stay inside the exact integer range in the three languages.
        prelude = function(lang, "mix", ["x", "y"], "2 * x + y") + function(
            lang, upgrade.new, ["left", "right"],
            "17 * left - 23 * right + ((left + 1000000000) % 1009) * ((right + 1000000000) % 1013)")
        args = upgrade.replacement.format(a="a", b="b", c="c")
        old = prelude + function(lang, upgrade.old, ["a", "b", "c"], f"{upgrade.new}({args})")
        cases = [[n, _expected(n, upgrade.oracle)] for n in (17, -7, 0, 1, -1, -2, 3, 4, 9, 32, 94, -37, 301)]
        prompt = (f"Migrate the {lang} client. {upgrade.brief} "
                  "Treat all quantities as signed integers. Extend formulas algebraically even for "
                  "zero or negative counts. No clamping. Calls are pure. The runner supplies the new API "
                  "and mix(x, y). Update all 12 calls directly in the bodies of north, south and west. "
                  "Preserve all other calculations and signatures. No new declarations, imports or shims.")
        task = case(lang, upgrade.name, prompt, _client(lang, upgrade, updated=False),
                    _client(lang, upgrade, updated=True), cases, prelude, old, upgrade.new)
        yield replace(task, split="challenge", level=5)
