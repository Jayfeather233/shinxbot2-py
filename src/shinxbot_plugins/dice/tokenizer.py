"""Tokenizer, parser and evaluator for the default ``dice`` plugin.

This is a direct port of the reference ``dice_tokenizer.hpp``.  The public
surface intentionally keeps the original names (``Lexer``, ``Parser``,
``ExpTree``, ``reduceAll``) so traces can be compared with the C++ plugin.
Only the random source is injectable: pass any object exposing ``randint``,
``random`` and ``normalvariate`` (``random.Random``/``random.SystemRandom``).
"""

from __future__ import annotations

import math
import random
import sys
from enum import Enum, auto
from typing import Any


class TokenType(Enum):
    NUM = auto()
    PLUS = auto()
    MINUS = auto()
    MUL = auto()
    DIV = auto()
    POW = auto()
    D = auto()
    MIN_FUNC = auto()
    MAX_FUNC = auto()
    LPAREN = auto()
    RPAREN = auto()
    COMMA = auto()
    END = auto()


class OpType(Enum):
    NUMBER = auto()
    ADD = auto()
    SUB = auto()
    NEG = auto()
    MUL = auto()
    DIV = auto()
    POW = auto()
    D_UNARY = auto()
    D_BINARY = auto()
    MINFUNC = auto()
    MAXFUNC = auto()
    MINLISTFUNC = auto()
    MAXLISTFUNC = auto()
    LISTFUNCRENDERING = auto()


class DiceMode(Enum):
    SUM = auto()
    MIN = auto()
    MAX = auto()


_OP_NAMES = {
    OpType.ADD: "ADD",
    OpType.SUB: "SUB",
    OpType.NEG: "NEG",
    OpType.MUL: "MUL",
    OpType.DIV: "DIV",
    OpType.POW: "POW",
    OpType.D_UNARY: "D_UNARY",
    OpType.D_BINARY: "D_BINARY",
    OpType.MINFUNC: "MINFUNC",
    OpType.MAXFUNC: "MAXFUNC",
    OpType.MINLISTFUNC: "MINLISTFUNC",
    OpType.MAXLISTFUNC: "MAXLISTFUNC",
    OpType.LISTFUNCRENDERING: "LISTFUNCRENDERING",
}

_OP_SYMBOLS = {
    OpType.ADD: "+",
    OpType.SUB: "-",
    OpType.NEG: "-",
    OpType.MUL: "*",
    OpType.DIV: "/",
    OpType.POW: "^",
    OpType.D_UNARY: "d",
    OpType.D_BINARY: "d",
    OpType.MINFUNC: "min",
    OpType.MAXFUNC: "max",
    OpType.MINLISTFUNC: "min",
    OpType.MAXLISTFUNC: "max",
    OpType.LISTFUNCRENDERING: "",
}


class DiceError(RuntimeError):
    """Raised when the expression cannot be parsed or reduced."""


def _c_int(value: float) -> int:
    """Emulate an x86 truncating ``double -> int`` conversion (overflow -> INT_MIN)."""

    if math.isnan(value) or math.isinf(value):
        return -2147483648
    result = int(value)
    if result < -2147483648 or result > 2147483647:
        return -2147483648
    return result


def _wrap_int32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value >= 0x80000000 else value


def _round_calc(value: float) -> int:
    # C++: int(value < 0 ? value - 0.4999 : value + 0.4999)
    return _c_int(value - 0.4999 if value < 0 else value + 0.4999)


def _pow(base: float, exponent: float) -> float:
    try:
        return math.pow(base, exponent)
    except OverflowError:
        if base < 0:
            if math.isfinite(exponent) and exponent == int(exponent):
                return -math.inf if int(exponent) % 2 else math.inf
            return math.nan
        return math.inf
    except ValueError:
        if base == 0.0 and exponent < 0:
            return math.inf
        return math.nan


def _std_round(value: float) -> float:
    if math.isnan(value) or math.isinf(value):
        return value
    if value >= 0:
        return float(math.floor(value + 0.5))
    return float(math.ceil(value - 0.5))


def _format_large_float(value: float) -> str:
    """Shortest round-trip decimal for magnitudes outside the int32 range.

    Python's repr switches to scientific notation for sufficiently large or
    small doubles and strips meaningless trailing zeroes. Normalise its
    exponent spelling (``1e+200`` -> ``1e200``, ``1e-07`` -> ``1e-7``) so chat
    output stays compact instead of expanding a huge fixed-point integer.
    """

    text = repr(float(value))
    if "e" in text or "E" in text:
        mantissa, _, exponent = text.lower().partition("e")
        return f"{mantissa}e{int(exponent)}"
    if text.endswith(".0"):
        return text[:-2]
    return text


def my_to_string(num: Any) -> str:
    """Port of the overloaded ``myToString`` helpers."""

    if isinstance(num, float):
        if math.isnan(num):
            return "nan"
        if math.isinf(num):
            return "inf" if num > 0 else "-inf"
        # The C++ path narrows near-integers through a 32-bit int. Outside
        # that range it produced enormous fixed-point strings such as
        # 100^100 -> 99999...; use concise shortest-round-trip notation there.
        if abs(num) >= 2**31:
            return _format_large_float(num)
        inum = _c_int(num + 0.4999)
        if num < 0:
            inum = _c_int(num - 0.4999)
        if abs(num - inum) < 0.0001:
            return str(inum)
        # std::to_string(double) is fixed notation with six fractional digits.
        return f"{num:.6f}"
    return str(num)


# Keep the C++ spelling as an alias for readers/tests coming from the header.
myToString = my_to_string


def _fmt_default_double(value: float) -> str:
    """Best-effort ``fmt::format("{}", double)`` for the values produced here."""

    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    text = repr(float(value))
    if text.endswith(".0"):
        return text[:-2]
    return text


def _fmt_fixed0(value: float) -> str:
    if math.isnan(value) or math.isinf(value):
        return _fmt_default_double(value)
    return f"{float(value):.0f}"


def get_priority(op: OpType) -> int:
    if op in (OpType.ADD, OpType.SUB, OpType.NEG):
        return 1
    if op in (OpType.MUL, OpType.DIV):
        return 2
    if op is OpType.POW:
        return 3
    if op in (OpType.MINFUNC, OpType.MAXFUNC):
        return 4
    if op in (
        OpType.D_UNARY,
        OpType.D_BINARY,
        OpType.MINLISTFUNC,
        OpType.MAXLISTFUNC,
    ):
        return 5
    return 0


# C++ spelling.
getPreority = get_priority


def op_to_string_name(op: OpType, value: Any) -> str:
    if op is OpType.NUMBER:
        return my_to_string(value)
    return _OP_NAMES.get(op, "UNKNOWN")


def op_to_string(op: OpType, value: Any) -> str:
    if op is OpType.NUMBER:
        return my_to_string(value)
    return _OP_SYMBOLS.get(op, "UNKNOWN")


def dice_random(maxi: int, rng: Any = None) -> int:
    if maxi <= 0:
        return 0
    if rng is None:
        rng = random.SystemRandom()
    return int(rng.randint(1, maxi))


def dice_random_f(rng: Any = None) -> float:
    if rng is None:
        rng = random.SystemRandom()
    return float(rng.random())


def normal_sample(mean: float, stddev: float, rng: Any = None) -> float:
    if stddev <= 0 or not math.isfinite(stddev):
        return mean
    if rng is None:
        rng = random.SystemRandom()
    return float(rng.normalvariate(mean, stddev))


class Token:
    __slots__ = ("type", "value")

    def __init__(self, token_type: TokenType, value: int = 0) -> None:
        self.type = token_type
        self.value = value

    def __repr__(self) -> str:
        return f"Token({self.type.name}, {self.value})"


class ExpTree:
    __slots__ = ("op", "value", "calc_val", "rendered_str", "left", "right")

    def __init__(
        self,
        op: OpType | int,
        left: ExpTree | None = None,
        right: ExpTree | None = None,
    ) -> None:
        if isinstance(op, OpType):
            self.op = op
            self.value = 0
            self.calc_val = 0.0
        else:
            self.op = OpType.NUMBER
            self.value = int(op)
            self.calc_val = float(op)
        self.rendered_str = ""
        self.left = left
        self.right = right

    # ------------------------------------------------------------- rendering
    def output(self) -> str:
        if self.op is OpType.NUMBER:
            return my_to_string(self.calc_val)
        if self.op is OpType.D_UNARY:
            return f"d{self.right.output()}"
        if self.op is OpType.NEG:
            return f"-{self.right.output()}"
        if self.op is OpType.MINFUNC:
            return f"min({self.right.output()})"
        if self.op is OpType.MAXFUNC:
            return f"max({self.right.output()})"
        if self.op in (OpType.MINLISTFUNC, OpType.MAXLISTFUNC):
            args = self.collect_func_args()
            return f"{op_to_string(self.op, self.value)}({','.join(arg.output() for arg in args)})"
        if self.op is OpType.LISTFUNCRENDERING:
            return self.rendered_str

        left_str = self.left.output() if self.left else ""
        right_str = self.right.output() if self.right else ""
        if get_priority(self.op) > 1:
            if (
                self.left
                and self.left.op is not OpType.NUMBER
                and get_priority(self.left.op) < get_priority(self.op)
            ):
                left_str = f"({left_str})"
            if (
                self.right
                and self.right.op is not OpType.NUMBER
                and get_priority(self.right.op) < get_priority(self.op)
            ):
                right_str = f"({right_str})"
        return f"{left_str}{op_to_string(self.op, self.value)}{right_str}"

    def output_postfix(self) -> str:
        result = ""
        if self.left:
            result += self.left.output_postfix() + " "
        if self.right:
            result += self.right.output_postfix() + " "
        if self.op is OpType.NUMBER:
            result += my_to_string(self.value)
        else:
            result += op_to_string(self.op, self.value)
        return result

    # C++ spelling.
    outputPostfix = output_postfix

    def collect_func_args(self) -> list[ExpTree]:
        args: list[ExpTree] = []
        if self.left:
            if self.left.op is self.op:
                args.extend(self.left.collect_func_args())
            else:
                args.append(self.left)
        if self.right:
            if self.right.op is self.op:
                args.extend(self.right.collect_func_args())
            else:
                args.append(self.right)
        return args

    collectFuncArgs = collect_func_args

    # ------------------------------------------------------------- evaluation
    def parse_val(self) -> None:
        if self.left:
            self.left.parse_val()
        if self.right:
            self.right.parse_val()
        if self.op is OpType.NUMBER:
            self.calc_val = float(self.value)
        else:
            self.calc_val = 0.0

    parseVal = parse_val

    def remove_children(self) -> None:
        if self.left:
            self.left.remove_children()
            self.left = None
        if self.right:
            self.right.remove_children()
            self.right = None

    removeChildren = remove_children

    def reduce(self) -> bool:
        self.rendered_str = ""
        if self.op is OpType.NUMBER:
            self.rendered_str = my_to_string(self.calc_val)
            return True
        if self.op is OpType.LISTFUNCRENDERING:
            self.op = OpType.NUMBER
            self.rendered_str = my_to_string(self.calc_val)
            return True
        if self.op in (OpType.MINLISTFUNC, OpType.MAXLISTFUNC):
            args = self.collect_func_args()
            all_reduced = True
            for arg in args:
                if not arg.reduce():
                    all_reduced = False
            self.rendered_str = f"{op_to_string(self.op, self.calc_val)}("
            self.rendered_str += ",".join(arg.rendered_str for arg in args)
            self.rendered_str += ")"
            if all_reduced:
                if self.op is OpType.MINLISTFUNC:
                    result = sys.float_info.max
                    for arg in args:
                        result = min(result, arg.calc_val)
                else:
                    result = -sys.float_info.max
                    for arg in args:
                        result = max(result, arg.calc_val)
                self.calc_val = result
                self.op = OpType.LISTFUNCRENDERING
                self.rendered_str += "=" + my_to_string(self.calc_val)
                self.remove_children()
            return False

        left_reduced = self.left.reduce() if self.left else True
        right_reduced = self.right.reduce() if self.right else True
        left_str = self.left.rendered_str if self.left else ""
        right_str = self.right.rendered_str if self.right else ""
        if get_priority(self.op) > 1:
            if self.left and (
                (
                    self.left.op is not OpType.NUMBER
                    and get_priority(self.left.op) < get_priority(self.op)
                )
                or get_priority(self.left.op) == get_priority(OpType.D_BINARY)
            ):
                left_str = f"({left_str})"
            if self.right and (
                (
                    self.right.op is not OpType.NUMBER
                    and get_priority(self.right.op) < get_priority(self.op)
                )
                or get_priority(self.right.op) == get_priority(OpType.D_BINARY)
            ):
                right_str = f"({right_str})"
        self.rendered_str = f"{left_str}{op_to_string(self.op, self.calc_val)}{right_str}"

        if left_reduced and right_reduced:
            left_val = self.left.calc_val if self.left else 0.0
            right_val = self.right.calc_val if self.right else 0.0
            if self.op is OpType.ADD:
                self.calc_val = left_val + right_val
            elif self.op is OpType.SUB:
                self.calc_val = left_val - right_val
            elif self.op is OpType.NEG:
                self.calc_val = -right_val
            elif self.op is OpType.MUL:
                self.calc_val = left_val * right_val
            elif self.op is OpType.DIV:
                self.calc_val = left_val / right_val if right_val != 0 else 0.0
            elif self.op is OpType.POW:
                self.calc_val = _pow(left_val, right_val)
            elif self.op in (OpType.MINFUNC, OpType.MAXFUNC):
                self.calc_val = right_val
            else:
                return False

            self.op = OpType.NUMBER
            self.rendered_str = my_to_string(self.calc_val)
            self.left = None
            self.right = None
            return True
        return False

    def do_dice(self, mode: DiceMode = DiceMode.SUM, rng: Any = None) -> bool:
        if rng is None:
            rng = random.SystemRandom()
        if self.op is OpType.LISTFUNCRENDERING:
            return True
        self.rendered_str = ""

        if self.op is OpType.D_UNARY:
            assert self.right is not None
            if self.right.op is not OpType.NUMBER:
                ret = self.right.do_dice(mode, rng)
                if self.right and (
                    (
                        self.right.op is not OpType.NUMBER
                        and get_priority(self.right.op) < get_priority(self.op)
                    )
                    or get_priority(self.right.op) == get_priority(OpType.D_BINARY)
                ):
                    self.rendered_str = f"d({self.right.rendered_str})"
                else:
                    self.rendered_str = "d" + self.right.rendered_str
                return ret
            sides = _round_calc(self.right.calc_val)
            rval = dice_random(sides, rng)
            self.calc_val = float(rval)
            self.rendered_str = f"(d{sides}={rval})"
            self.op = OpType.NUMBER
            self.right = None
            return True

        if self.op in (OpType.MINFUNC, OpType.MAXFUNC):
            if not self.right:
                return False
            child_mode = DiceMode.MIN if self.op is OpType.MINFUNC else DiceMode.MAX
            if self.right.op is not OpType.NUMBER:
                ret = self.right.do_dice(child_mode, rng)
                if self.right.op is not OpType.NUMBER:
                    label = "min" if self.op is OpType.MINFUNC else "max"
                    self.rendered_str = f"{label}({self.right.rendered_str})"
                else:
                    self.rendered_str = self.right.rendered_str
                return ret
            self.calc_val = self.right.calc_val
            self.rendered_str = my_to_string(self.calc_val)
            self.op = OpType.NUMBER
            self.right = None
            return True

        if self.op in (OpType.MINLISTFUNC, OpType.MAXLISTFUNC):
            if not self.left and not self.right:
                return False
            args = self.collect_func_args()
            result = False
            for arg in args:
                if arg.op is not OpType.NUMBER:
                    if arg.do_dice(DiceMode.SUM, rng):
                        result = True
            label = "min" if self.op is OpType.MINLISTFUNC else "max"
            self.rendered_str = label + "(" + ",".join(arg.rendered_str for arg in args) + ")"
            return result

        if self.op is OpType.D_BINARY:
            if (
                not self.left
                or not self.right
                or self.left.op is not OpType.NUMBER
                or self.right.op is not OpType.NUMBER
            ):
                if not self.left or not self.right:
                    return False
                ret1 = self.left.do_dice(mode, rng)
                ret2 = self.right.do_dice(mode, rng)
                left_str = self.left.rendered_str
                right_str = self.right.rendered_str
                if self.left and (
                    (
                        self.left.op is not OpType.NUMBER
                        and get_priority(self.left.op) < get_priority(self.op)
                    )
                    or get_priority(self.left.op) == get_priority(OpType.D_BINARY)
                ):
                    left_str = f"({left_str})"
                if self.right and (
                    (
                        self.right.op is not OpType.NUMBER
                        and get_priority(self.right.op) < get_priority(self.op)
                    )
                    or get_priority(self.right.op) == get_priority(OpType.D_BINARY)
                ):
                    right_str = f"({right_str})"
                self.rendered_str = f"{left_str}d{right_str}"
                return ret1 or ret2

            num = _round_calc(self.left.calc_val)
            sides = _round_calc(self.right.calc_val)
            rval = 0.0
            if mode is DiceMode.SUM:
                if num >= 100:
                    if sides >= 1:
                        mean = num * (sides + 1.0) / 2.0
                        stddev = math.sqrt(num * (sides * sides - 1) / 12.0)
                        rval = _std_round(normal_sample(mean, stddev, rng))
                        if rval < num:
                            rval = float(num)
                        if rval > num * sides:
                            rval = float(num * sides)
                    self.rendered_str = f"({num}d{sides}={_fmt_default_double(rval)})"
                elif num >= 20:
                    for _ in range(num):
                        rval += dice_random(sides, rng)
                    self.rendered_str = f"({num}d{sides}={_fmt_default_double(rval)})"
                else:
                    rolls: list[str] = []
                    for _ in range(num):
                        rrval = dice_random(sides, rng)
                        rval += rrval
                        rolls.append(str(rrval))
                    if num <= 1:
                        self.rendered_str = f"({num}d{sides}={_fmt_default_double(rval)})"
                    else:
                        self.rendered_str = (
                            f"({num}d{sides}={_fmt_default_double(rval)}=({'+'.join(rolls)}))"
                        )
            else:
                best = 2147483647 if mode is DiceMode.MIN else -2147483648
                label = "min" if mode is DiceMode.MIN else "max"
                if num >= 100:
                    if sides >= 1:
                        rrval = dice_random_f(rng)
                        if mode is DiceMode.MAX:
                            rval = float(math.ceil(_pow(rrval, 1.0 / num) * sides))
                        else:
                            rval = float(
                                max(1.0, math.floor((1.0 - _pow(rrval, 1.0 / num)) * sides))
                            )
                    else:
                        rval = 0.0
                    self.rendered_str = f"({num}d{sides}{label}={_fmt_fixed0(rval)})"
                elif num >= 20:
                    for _ in range(num):
                        rrval = dice_random(sides, rng)
                        if mode is DiceMode.MIN:
                            best = min(best, rrval)
                        else:
                            best = max(best, rrval)
                    rval = 0.0 if best == 2147483647 or best == -2147483648 else float(best)
                    self.rendered_str = f"({num}d{sides}{label}={_fmt_fixed0(rval)})"
                else:
                    rolls = []
                    for _ in range(num):
                        rrval = dice_random(sides, rng)
                        rolls.append(str(rrval))
                        if mode is DiceMode.MIN:
                            best = min(best, rrval)
                        else:
                            best = max(best, rrval)
                    rval = 0.0 if best == 2147483647 or best == -2147483648 else float(best)
                    if num <= 1:
                        self.rendered_str = f"({num}d{sides}{label}={_fmt_fixed0(rval)})"
                    else:
                        self.rendered_str = (
                            f"({num}d{sides}{label}={_fmt_fixed0(rval)}=({','.join(rolls)}))"
                        )
            self.calc_val = float(rval)
            self.op = OpType.NUMBER
            self.left = None
            self.right = None
            return True

        left_done = self.left.do_dice(mode, rng) if self.left else False
        right_done = self.right.do_dice(mode, rng) if self.right else False
        left_str = self.left.rendered_str if self.left else ""
        right_str = self.right.rendered_str if self.right else ""
        if (
            self.left
            and self.left.op is not OpType.NUMBER
            and get_priority(self.left.op) < get_priority(self.op)
        ):
            left_str = f"({left_str})"
        if (
            self.right
            and self.right.op is not OpType.NUMBER
            and get_priority(self.right.op) < get_priority(self.op)
        ):
            right_str = f"({right_str})"
        self.rendered_str = f"{left_str}{op_to_string(self.op, self.calc_val)}{right_str}"
        return left_done or right_done

    doDice = do_dice


_WHITESPACE = " \t\n\v\f\r"


class Lexer:
    def __init__(self, text: str) -> None:
        self.s = text
        self.pos = 0

    def next(self) -> Token:
        s = self.s
        n = len(s)
        while self.pos < n and s[self.pos] in _WHITESPACE:
            self.pos += 1
        if self.pos >= n:
            return Token(TokenType.END, 0)

        c = s[self.pos]
        if "0" <= c <= "9":
            val = 0
            while self.pos < n and "0" <= s[self.pos] <= "9":
                val = _wrap_int32(val * 10 + (ord(s[self.pos]) - ord("0")))
                self.pos += 1
            return Token(TokenType.NUM, val)

        if c.isascii() and c.isalpha():
            ident: list[str] = []
            while self.pos < n and s[self.pos].isascii() and s[self.pos].isalpha():
                ident.append(s[self.pos].lower())
                self.pos += 1
            word = "".join(ident)
            if word == "d":
                return Token(TokenType.D, 0)
            if word == "min":
                return Token(TokenType.MIN_FUNC, 0)
            if word == "max":
                return Token(TokenType.MAX_FUNC, 0)
            raise DiceError("Invalid identifier")

        self.pos += 1
        punctuation = {
            "+": TokenType.PLUS,
            "-": TokenType.MINUS,
            "*": TokenType.MUL,
            "/": TokenType.DIV,
            "^": TokenType.POW,
            "(": TokenType.LPAREN,
            ")": TokenType.RPAREN,
            ",": TokenType.COMMA,
        }
        token_type = punctuation.get(c)
        if token_type is not None:
            return Token(token_type, 0)
        raise DiceError("Invalid character")


class Parser:
    def __init__(self, text: str) -> None:
        self.lexer = Lexer(text)
        self.cur = Token(TokenType.END, 0)
        self._next()

    def _next(self) -> None:
        self.cur = self.lexer.next()

    def parse(self) -> ExpTree:
        return self._parse_add_sub()

    def _parse_add_sub(self) -> ExpTree:
        node = self._parse_mul_div()
        while self.cur.type in (TokenType.PLUS, TokenType.MINUS):
            op = self.cur.type
            self._next()
            right = self._parse_mul_div()
            node = ExpTree(
                OpType.ADD if op is TokenType.PLUS else OpType.SUB,
                node,
                right,
            )
        return node

    def _parse_mul_div(self) -> ExpTree:
        node = self._parse_power()
        while self.cur.type in (TokenType.MUL, TokenType.DIV):
            op = self.cur.type
            self._next()
            right = self._parse_power()
            node = ExpTree(
                OpType.MUL if op is TokenType.MUL else OpType.DIV,
                node,
                right,
            )
        return node

    def _parse_power(self) -> ExpTree:
        node = self._parse_d_level()
        while self.cur.type is TokenType.POW:
            self._next()
            right = self._parse_d_level()
            node = ExpTree(OpType.POW, node, right)
        return node

    def _parse_d_level(self) -> ExpTree:
        if self.cur.type is TokenType.PLUS:
            self._next()
            return self._parse_d_level()
        if self.cur.type is TokenType.MINUS:
            self._next()
            right = self._parse_d_level()
            return ExpTree(OpType.NEG, None, right)

        if self.cur.type is TokenType.D:
            self._next()
            right = self._parse_d_level()
            node = ExpTree(OpType.D_UNARY, None, right)
        else:
            node = self._parse_primary()

        while self.cur.type is TokenType.D:
            self._next()
            right = self._parse_d_level()
            node = ExpTree(OpType.D_BINARY, node, right)
        return node

    def _parse_primary(self) -> ExpTree:
        if self.cur.type is TokenType.NUM:
            val = self.cur.value
            self._next()
            return ExpTree(val)

        if self.cur.type is TokenType.LPAREN:
            self._next()
            node = self._parse_add_sub()
            if self.cur.type is not TokenType.RPAREN:
                raise DiceError("Missing )")
            self._next()
            return node

        if self.cur.type in (TokenType.MIN_FUNC, TokenType.MAX_FUNC):
            func = OpType.MINFUNC if self.cur.type is TokenType.MIN_FUNC else OpType.MAXFUNC
            self._next()
            if self.cur.type is not TokenType.LPAREN:
                raise DiceError("Missing (")
            self._next()
            node = self._parse_add_sub()
            while self.cur.type is TokenType.COMMA:
                if func is OpType.MINFUNC:
                    func = OpType.MINLISTFUNC
                elif func is OpType.MAXFUNC:
                    func = OpType.MAXLISTFUNC
                self._next()
                next_arg = self._parse_add_sub()
                node = ExpTree(func, node, next_arg)
            if self.cur.type is not TokenType.RPAREN:
                raise DiceError("Missing )")
            self._next()
            if func in (OpType.MINFUNC, OpType.MAXFUNC):
                return ExpTree(func, None, node)
            return node

        raise DiceError("Invalid expression")


def reduce_all(node: ExpTree | None, rng: Any = None) -> list[str]:
    if rng is None:
        rng = random.SystemRandom()
    steps: list[str] = []
    if node is None:
        return steps
    node.parse_val()
    while True:
        reduced = node.reduce()
        if reduced:
            steps.append(node.rendered_str)
            break
        diced = node.do_dice(DiceMode.SUM, rng)
        steps.append(node.rendered_str)
        if not diced:
            raise DiceError(f"Failed to reduce or do dice for node: {node.rendered_str}")
    return steps


# C++ spelling.
reduceAll = reduce_all


def format_reply(expression: str, rng: Any = None) -> str:
    """Evaluate an already trimmed/dot-stripped expression into reply text."""

    if rng is None:
        rng = random.SystemRandom()
    tree = Parser(expression).parse()
    ori = tree.output()
    steps = reduce_all(tree, rng)
    rendered_steps = "".join("\n=" + step for step in steps)
    if len(rendered_steps) < 300:
        ori += rendered_steps
    else:
        tree.reduce()
        ori += f" = {tree.rendered_str}"
    return ori


__all__ = [
    "DiceError",
    "DiceMode",
    "ExpTree",
    "Lexer",
    "OpType",
    "Parser",
    "Token",
    "TokenType",
    "dice_random",
    "dice_random_f",
    "format_reply",
    "getPreority",
    "get_priority",
    "myToString",
    "my_to_string",
    "normal_sample",
    "op_to_string",
    "op_to_string_name",
    "reduceAll",
    "reduce_all",
]
