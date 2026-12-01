from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

__all__ = ["LOAD_ALARM", "STYLE", "Finding", "Rule", "RULES", "Controller", "CONTROLLERS",
           "lint_job", "lint_file", "main"]

LOAD_ALARM = "LOAD-ALARM"
STYLE = "STYLE"


_GT = "verified controller-format reference records"
_ERR = "178643-1CD p.237-239 (9.1 error list)"
_INF = "178649-1CD"
_OPS = "178645-1CD"
_ALIVE = "controller load-format requirements"


@dataclass(frozen=True)
class Rule:
    id: str
    severity: str
    summary: str
    source: str


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    line: int
    text: str
    message: str
    source: str

    def __str__(self) -> str:
        where = f"line {self.line}" if self.line else "file"
        return f"{where}: {self.severity} {self.rule}: {self.message} [{self.source}] | {self.text}"


_RULE_LIST = (

    Rule("EOL-STRAY-CR", LOAD_ALARM, "a CR not followed by LF",
         "alarm 2030: CR-CR-LF leaves a CR in //NAME (controller validation)"),
    Rule("EOL-CRLF", STYLE, "a line ending that is not CRLF, or no CRLF after the last line",
         "the controller's own saves are CRLF (VAR.DAT, ALMHIST.DAT, the CND files) and so is "
         "every job known to have loaded; no LF-only load was ever tried (git stores the "
         "pendant exports LF, so their original bytes cannot say)"),
    Rule("FILE-ASCII", STYLE, "a byte outside 7-bit ASCII",
         f"{_GT}: all ASCII; the emitter writes ASCII (jbi._ascii_only)"),
    Rule("FILE-BLANK", STYLE, "an empty line", f"{_GT}: no empty line"),
    Rule("TRAILING-SPACE", STYLE, "whitespace after the last character of a non-comment line",
         f"{_GT}: only bare \"' \" comment lines end in a space"),

    Rule("HDR-RECORD", LOAD_ALARM, "a header line that is not a well-formed record of the job format",
         f"3190 'Error in JOB data record' {_ERR}; record forms from {_GT}"),
    Rule("HDR-MISSING", LOAD_ALARM, "/JOB, //NAME, //POS, ///NPOS, //INST, ///DATE or ///ATTR missing",
         f"3190 / 3210 'Position No. storage area not found' {_ERR}; {_GT}: all present"),
    Rule("HDR-ORDER", STYLE, "header records out of the controller's order",
         f"{_GT}: /JOB //NAME [///FOLDERNAME] //POS ///NPOS [pos] //INST ///DATE [///COMM] "
         "///ATTR [///GROUP1] [///LVARS]"),
    Rule("HDR-UNSEEN", STYLE, "a header record no ground-truth job carries; its form is unproven",
         f"{_GT}; record names from 3190 sub-codes {_ERR}"),
    Rule("NAME-LENGTH", LOAD_ALARM, "job name empty or over 32 characters",
         f"{_OPS} p.110 (3.1.3.1: 32 characters max); 3220[47] JOB NAME data error {_ERR}"),
    Rule("NAME-CHARS", LOAD_ALARM, "whitespace or a control character in a job name",
         "alarm 2030 (undefined job name) for a CR or control character in //NAME (controller validation)"),
    Rule("NAME-PENDANT", STYLE, "a job-name character the pendant cannot enter",
         f"{_OPS} p.54 (1.2.6.3: no lower case or decimal point in a job name); {_GT} names "
         "use A-Z 0-9 - _ ' ( ) (lower case only in RoboDK output)"),
    Rule("FOLDER-LENGTH", LOAD_ALARM, "///FOLDERNAME empty or over 32 characters",
         f"{_OPS} p.303 (5.5: up to 32 one-byte characters); 3370 incorrect folder name {_ERR}"),
    Rule("FOLDER-STYLE", STYLE, "///FOLDERNAME not right after //NAME, NONE, or unusual characters",
         f"{_GT}: foldered jobs carry it on line 3, names A-Z 0-9 - (verified controller folder behavior)"),
    Rule("NPOS-FORMAT", LOAD_ALARM, "///NPOS is not six non-negative integers",
         f"3190[1] NPOS record {_ERR}; {_GT}: 'C,BC,EC,P,BP,EX'"),
    Rule("NPOS-COUNT", LOAD_ALARM, "a ///NPOS count differs from its position records",
         f"3190[1] {_ERR}; {_GT}: 274 of 274 agree"),
    Rule("POS-RECORD", LOAD_ALARM,
         "a malformed position record: duplicate, non-integer pulse, wrong axis count, no ///PULSE",
         f"3190[4] position data section {_ERR}; axes per group from SYSTEM.SYS (R1 6, S1 1) and "
         f"{_GT} (8773 C records x6, 274 EC x1)"),
    Rule("POS-NUMBERING", STYLE, "C/BC/EC records not numbered 0..n-1 in file order",
         f"{_GT}: every C/EC list is contiguous from 00000 (P/EX records copy variables)"),
    Rule("POS-TYPE", STYLE, "///POSTYPE other than PULSE: Cartesian records are never-guess",
         f"{_GT}: 246 of 246 PULSE; project hard rule (Cartesian records stay never-guess)"),
    Rule("TOOL-RECORD", LOAD_ALARM, "///TOOL is not an integer 0-63",
         f"3190[3] TOOL record {_ERR}; 64 tool files (deployment documentation)"),
    Rule("DATE-TIME", LOAD_ALARM, "///DATE is not a valid 'YYYY/MM/DD HH:MM'",
         f"date-only ///DATE is refused by the controller ({_ALIVE}); 3190[6] {_ERR}"),
    Rule("DATE-FORM", STYLE, "///DATE carries seconds",
         f"{_GT}: 274 of 274 are 'YYYY/MM/DD HH:MM'"),
    Rule("COMM-LENGTH", LOAD_ALARM, "///COMM job comment over 32 characters",
         f"{_OPS} p.111 (3.1.3.3: up to 32 characters); 3190[7] COMM record {_ERR}"),
    Rule("ATTR-RECORD", LOAD_ALARM, "///ATTR empty or malformed",
         f"3190[8] ATTR record {_ERR}"),
    Rule("ATTR-UNSEEN", STYLE, "a ///ATTR flag no ground-truth job carries",
         f"{_GT}: SC,RW / SC,RW,MC / SC,RO"),
    Rule("GROUP-RECORD", LOAD_ALARM, "a control group the controller does not have, or moves with no group",
         f"3190[9] GROUP record {_ERR}; SYSTEM.SYS (LC R1+S1, HC10 R1); "
         f"{_INF} p.254 Table 2-1 (job type and control group)"),
    Rule("LVARS-RECORD", LOAD_ALARM, "///LVARS is not eight non-negative integers",
         f"3190[10] LVARS record {_ERR}; {_GT}: 'B,I,D,R,S,P,BP,EX' counts"),

    Rule("NOP-END", LOAD_ALARM, "the instructions do not open with NOP and close with END",
         f"3200 'NOP or END instruction not found' {_ERR}"),
    Rule("AFTER-END", STYLE, "text after END", f"{_GT}: END is the last line"),
    Rule("INDENT-SPACE", LOAD_ALARM, "an instruction line that starts with a space",
         f"alarm 3220[8] on load (controller validation; {_ALIVE})"),
    Rule("INDENT-FORM", STYLE, "indentation is not one TAB per block level (+ one space before an instruction)",
         f"{_GT}: R1-TOUCH/R1-EDGE/R1-CIRCLE indent TABs per level, a space before an "
         "instruction, none before a comment or label"),
    Rule("COMMENT-LENGTH", LOAD_ALARM, "a ' comment longer than 32 characters after the '",
         f"alarm 3220[58] on load (controller validation); {_INF} p.96; {_OPS} p.753"),
    Rule("STEP-COMMENT", STYLE, "a // step comment over 32 characters",
         f"{_GT}: 6 // comments, the longest 10 characters; ' comments are capped at 32"),
    Rule("LABEL-FORM", LOAD_ALARM, "a label that is empty or over 8 characters",
         f"{_INF} p.95 and p.76 (label string: 8 characters); {_OPS} p.752; 3220[46]"),
    Rule("LABEL-UNDEFINED", STYLE, "JUMP to a label the job does not define",
         f"{_INF} p.95 note: a label is effective only in its own job"),
    Rule("INSTR-UNKNOWN", LOAD_ALARM, "an instruction no manual or ground-truth job defines",
         f"3220[3] undefined instruction {_ERR}; vocabulary from {_INF} contents p.9-11 and "
         "1.7.4 p.44-45, 186973-1CD, 178657-1CD, 178660-1CD 9.1, and the ground truth"),
    Rule("INSTR-UNSEEN", STYLE, "a manual instruction no ground-truth job uses; its file form is unproven",
         f"{_GT}; never-guess rule (project rules)"),
    Rule("TAG-UNKNOWN", LOAD_ALARM, "a tag the manual does not define for this instruction",
         f"3220[3]/[9] undefined/invalid tag {_ERR}; tag tables {_INF} p.253-289 (moves), "
         "178657-1CD p.15-16 (SRCH)"),
    Rule("TAG-UNSEEN", STYLE, "a manual tag no ground-truth job uses with this instruction",
         f"{_GT}"),
    Rule("TAG-ORDER", LOAD_ALARM, "tags out of the syntax chart's order, or a tag given twice",
         f"{_INF} p.30 (1.6.2: the numbers give the tag order) and each instruction's chart"),
    Rule("VALUE-RANGE", LOAD_ALARM, "a numeric datum outside the manual's range",
         f"3220[20]/[21] MIN/MAX value over {_ERR}; ranges per tag in RANGES"),
    Rule("VALUE-MANUAL", STYLE, "a value the manual's range excludes but a ground-truth job holds",
         f"{_INF} p.384 (WEV# 1-255) vs HC10 FISBANE.JBI (WVON WEV#(0))"),
    Rule("VALUE-DECIMALS", STYLE, "a numeric tag written with other decimals than the ground truth",
         f"{_GT}: V= one decimal, VJ= and T= two decimals; other decimal counts can still load on the controller"),
    Rule("SRCH-DIS", LOAD_ALARM, "SRCH DIS= finer than whole 0.1 mm",
         "sub-0.1 mm DIS values are refused on load (controller validation); 178657-1CD p.16 (0.1 mm unit)"),
    Rule("SRCH-TARGET", STYLE, "SRCH on a position constant",
         f"{_GT}: every SRCH targets a P/LP variable; C-target SRCH is unverified"),
    Rule("STRING-LENGTH", LOAD_ALARM, "an MSG or SETUALM string over 32 characters",
         f"{_INF} p.103 (MSG) and p.115 (SETUALM): 32 characters"),
    Rule("JOB-REF", LOAD_ALARM, "a CALL/JUMP JOB: target that is not a legal job name",
         f"{_OPS} p.110 (32 characters); alarm 2030 undefined job name"),
    Rule("BLOCK-STRUCTURE", LOAD_ALARM, "an unpaired IFTHENEXP/ELSEIFEXP/ELSE/ENDIF, SWITCH, WHILE or FOR",
         f"{_INF} p.32-34 (1.7: paired structured instructions) and p.44-45 (saved forms); "
         f"3220[13]/[14] syntax stack {_ERR}"),
    Rule("BLOCK-DEPTH", LOAD_ALARM, "structured blocks nested deeper than 10",
         f"{_INF} p.42 (S2C694 = 0 allows level 10; error 2271); S2C694 = 0 in both ALL.PRM"),
    Rule("POS-REF", LOAD_ALARM, "a move references a position record that does not exist, or a record "
         "appears outside a move",
         f"3190[4] {_ERR}; {_OPS} p.757 (SET takes no position constant)"),
    Rule("C-REUSE", LOAD_ALARM, "a position record used by more than one move",
         f"alarm 3190[4] on load (controller validation); {_INF} p.257 (revisiting a point "
         f"needs the optional point variable); {_GT}: no position record reuse"),
    Rule("C-UNUSED", LOAD_ALARM, "a position record no move uses (NPOS != number of moves)",
         f"NPOS == number of moves ({_ALIVE}); 3190[4] {_ERR}"),
    Rule("POS-ORDER", STYLE, "moves take their records out of order, or C and EC numbers differ",
         f"{_GT}: every move takes the next record, C and EC alike"),
    Rule("STATION-TAG", LOAD_ALARM, "a station record missing from a station-group move, or present "
         "without a station group",
         f"{_INF} p.257 (station teaching position: 'add the following tag') and p.255/p.268 "
         "Tables 2-2/2-4 (not available without a station)"),
    Rule("VAR-RANGE", LOAD_ALARM, "a variable number past the controller's variable count",
         "VAR.DAT ///SHARE (LC 250 each, BP 0; HC10 D 400, EX 0); 3220[21] MAX value over "
         f"{_ERR}"),
    Rule("LVAR-RANGE", LOAD_ALARM, "a local variable not declared by ///LVARS",
         f"{_INF} p.15 note (local variable count must be set in the job header); {_OPS} p.227"),
    Rule("JOB-SIZE", LOAD_ALARM, "more steps or instructions than the controller holds",
         "178642-1CD p.569 (memory: 200,000 steps, 10,000 instructions)"),
)
RULES: dict[str, Rule] = {r.id: r for r in _RULE_LIST}


@dataclass(frozen=True)
class Controller:

    name: str
    groups: dict
    share: dict


CONTROLLERS = {

    "lc": Controller("lc", {"RB1": 6, "ST1": 1},
                     {"B": 250, "I": 250, "D": 250, "R": 250, "S": 250, "P": 250, "BP": 0, "EX": 250}),

    "hc": Controller("hc", {"RB1": 6},
                     {"B": 250, "I": 250, "D": 400, "R": 250, "S": 250, "P": 250, "BP": 0, "EX": 0}),
}


_SEEN = frozenset("""
ADD ARCOF ARCON ARCSET CALL CASE CLEAR CLS CNVRT COMM DEC DIN DIV DOUT ELSE ELSEIFEXP END ENDIF
ENDSWITCH ENDWHILE GETARG GETE GETPRM GETS IFTHENEXP INC JUMP MFRAME MOVC MOVJ MOVL MOVS MSG MUL
NOP PAUSE PRINT PULSE RET SET SETE SETTM SETUALM SHCKRST SQRT SUB SWITCH TIMER WAIT WHILEEXP
WVOF WVON
""".split())


_MANUAL = frozenset("""
AOUT ARATION ARATIOF ANTOUT CWAIT INPUT ADVINIT ADVSTOP ABORT DIALOG DEFAULT FOR NEXT
LATESTJOB AND OR NOT XOR SIN COS ATAN MULMAT INVMAT GETPOS VAL VAL2STR ASC CHR$ MID$ LEN CAT$
STRSTR GETNAME SETFILE GETFILE SETREG GETREG SETPRM IMOV SPEED REFP SFTON SFTOF MSHIFT SFTON3D
SFTOF3D VWELD AWELD ARCCTS ARCCTE HAND HSEN TOOLON TOOLOF GUNCL SPOT STROKE STRWAIT ARCMONON
ARCMONOF SMOVL SMOVC SIMOV SREFP SSFTON SSFTOF SWVON SWVOF
""".split()) - _SEEN

_MOVES = ("MOVJ", "MOVL", "MOVC", "MOVS")
_POS_USERS = _MOVES + ("REFP", "SMOVL", "SMOVC")
_MOTION = _POS_USERS + ("IMOV", "SIMOV")


_MOVE_TAGS = {
    "MOVJ": (("VJ",), ("PL", "SPDL"), ("MT",), ("MTE",), ("NWAIT", "ENWAIT"), ("UNTIL", "NSRCH"),
             ("ACC",), ("DEC",), ("TRAP",)),
    "MOVL": (("V", "VR", "VE", "VMAX"), ("PL", "CR", "SPDL", "PD"), ("MTE",), ("NWAIT", "ENWAIT"),
             ("UNTIL", "SRCH", "ASRCH", "HPSRCH", "NSRCH"), ("ACC",), ("DEC",), ("TRAP",)),
    "MOVC": (("V", "VR", "VE"), ("PL", "SPDL"), ("MTE",), ("NWAIT", "ENWAIT"), ("ACC",), ("DEC",),
             ("COORD",), ("FPT",), ("TRAP",)),
    "MOVS": (("V", "VR", "VE"), ("PL", "SPDL"), ("NWAIT", "ENWAIT"), ("ACC",), ("DEC",), ("TRAP",)),
}

_MOVE_TAGS_SEEN = {"MOVJ": {"VJ", "PL"}, "MOVL": {"V", "PL", "SRCH"},
                   "MOVC": {"V", "PL", "FPT"}, "MOVS": {"V"}}


RANGES = {
    "VJ": (0.01, 100.0, 2, f"{_INF} p.259; {_OPS} p.747"),
    "V": (0.1, 1500.0, 1, f"{_OPS} p.747 (0.1-1500.0 mm/s); {_INF} p.270 (0.1 mm/s unit)"),
    "VR": (0.1, 360.0, None, f"{_OPS} p.747"),
    "VE": (0.01, 100.0, None, f"{_OPS} p.747"),
    "VMAX": (50, 100, 0, f"{_OPS} p.747"),
    "PL": (0, 8, 0, f"{_INF} p.259/p.272; {_OPS} p.747"),
    "CR": (0.1, 6553.5, None, f"{_INF} p.272"),
    "PD": (0.1, 6553.5, None, f"{_INF} p.272"),
    "SPDL": (0, 0, 0, f"{_INF} p.259"),
    "ACC": (20, 100, 0, f"{_INF} p.262"),
    "DEC": (20, 100, 0, f"{_INF} p.262"),
    "MT": (-32768, 32767, 0, f"{_INF} p.261"),
    "MTE": (-32768, 32767, 0, f"{_INF} p.261"),
    "COORD": (0, 1, 0, f"{_OPS} p.748"),
    "T": (0.01, 655.35, 2, f"{_INF} p.94 (TIMER), p.372; {_OPS} p.750-753; 178657-1CD p.16"),
    "DIS": (0.1, 6553.5, None, "178657-1CD p.16"),
    "RIN": (1, 4, 0, "178657-1CD p.16"),
    "ASF": (1, 1000, 0, f"{_INF} p.367; 186973-1CD p.36"),
    "AEF": (1, 1000, 0, f"{_INF} p.372; 186973-1CD p.58"),
    "WEV": (0, 255, 0, f"{_INF} p.384 (1-255); 0 held by HC10 FISBANE.JBI"),
    "IO": (1, 4096, 0, f"{_INF} p.47 (OT#), p.55 (IN#), p.340 (UNTIL)"),
    "ALARM": (8000, 8999, 0, f"{_INF} p.114"),
    "SUBCODE": (0, 255, 0, f"{_INF} p.115"),
    "SMODE": (0, 2, 0, f"{_INF} p.115"),
    "ELEMENT": (1, 8, 0, f"{_OPS} p.758 (SETE/GETE element 1-8)"),
}

_NUM_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_NUMVAR_RE = re.compile(r"L?[BID](?:\d{3}|\[[^\]]+\])")
_JOBNAME_OK = re.compile(r"[A-Z0-9_\-'()]+")
_HDR_ORDER = ("/JOB", "//NAME", "///FOLDERNAME", "//POS", "///NPOS", "//INST", "///DATE",
              "///COMM", "///ATTR", "///GROUP1", "///LVARS")
_POS_HDR = ("///TOOL", "///POSTYPE", "///PULSE")

_HDR_KNOWN_UNSEEN = ("///USER", "///RECTAN", "///RCONF", "///FRAME", "///JARGS")
_RECORD_RE = re.compile(r"(C|BC|EC|P|BP|EX)(\d{5})=(.*)")
_POS_KINDS = ("C", "BC", "EC", "P", "BP", "EX")
_ATTR_SEEN = frozenset({"SC", "RW", "RO", "MC"})
_GLOBAL_VAR = re.compile(r"(?<![A-Z0-9$_#*])(PX|BP|EX|B|I|D|R|S|P)(\d{3})(?![0-9])")
_LOCAL_VAR = re.compile(r"(?<![A-Z0-9$_#*])L(PX|BP|EX|B|I|D|R|S|P)(\d{3})(?![0-9])")
_VAR_SLOT = {"B": 0, "I": 1, "D": 2, "R": 3, "S": 4, "P": 5, "PX": 5, "BP": 6, "EX": 7}
_LVAR_ORDER = ("B", "I", "D", "R", "S", "P", "BP", "EX")
_POSREF_RE = re.compile(r"(?<![A-Z0-9$_#*])(C|BC|EC)(\d{5})(?![0-9])")
_MAX_STEPS, _MAX_INSTRUCTIONS = 200_000, 10_000


class _Lint:
    def __init__(self, data, controller: Controller):
        self.controller = controller
        self.findings: list[Finding] = []
        self.lines = self._split(data)


    def add(self, rule_id: str, line: int, text: str, message: str, source: str | None = None):
        rule = RULES[rule_id]
        self.findings.append(Finding(rule_id, rule.severity, line, text, message,
                                     source or rule.source))

    def _split(self, data) -> list[str]:
        raw = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
        if not raw.isascii():
            first = next(i for i, b in enumerate(raw) if b > 0x7F)
            self.add("FILE-ASCII", raw[:first].count(b"\n") + 1, "",
                     f"non-ASCII byte 0x{raw[first]:02X}")
        text = raw.decode("ascii", errors="replace")
        lines, pos, n, bad_lf = [], 0, len(text), []
        while pos < n:
            nl = text.find("\n", pos)
            end = n if nl < 0 else nl
            chunk = text[pos:end]
            if nl >= 0 and chunk.endswith("\r"):
                chunk = chunk[:-1]
            elif nl >= 0:
                bad_lf.append(len(lines) + 1)
            elif chunk:
                self.add("EOL-CRLF", len(lines) + 1, chunk, "no CRLF after the last line")
            if "\r" in chunk:
                self.add("EOL-STRAY-CR", len(lines) + 1, chunk.replace("\r", "\\r"),
                         "a CR inside the line (CR-CR-LF or a bare CR)")
                chunk = chunk.replace("\r", "")
            lines.append(chunk)
            pos = end + 1
        if bad_lf:
            more = f" (+{len(bad_lf) - 1} more)" if len(bad_lf) > 1 else ""
            self.add("EOL-CRLF", bad_lf[0], lines[bad_lf[0] - 1],
                     f"line ends in a bare LF{more}")
        return lines


    def run(self) -> list[Finding]:
        lines = self.lines
        for i, ln in enumerate(lines, 1):
            if ln == "":
                self.add("FILE-BLANK", i, ln, "empty line")
        if not lines:
            self.add("HDR-MISSING", 0, "", "empty file")
            return self.findings
        try:
            nop = lines.index("NOP")
            header = lines[:nop]
        except ValueError:
            nop = None
            self.add("NOP-END", 0, "", "no NOP line")
            inst = lines.index("//INST") if "//INST" in lines else len(lines)
            end = next((j for j in range(inst, len(lines)) if not lines[j].startswith("/")), len(lines))
            header = lines[:end]
        self.header(header)
        if nop is not None:
            self.instructions(nop)
        return self.findings

    def header(self, header: list[str]):
        self.name = self.folder = None
        self.npos = None
        self.groups: list[str] = []
        self.lvars = None
        self.records: dict[str, dict[int, int]] = {k: {} for k in _POS_KINDS}
        seen: list[tuple[str, int]] = []
        section, postype, pulse_seen = "start", None, False
        for i, ln in enumerate(header, 1):
            if ln != ln.lstrip():
                self.add("HDR-RECORD", i, ln, "header line starts with whitespace")
                continue
            m = _RECORD_RE.fullmatch(ln)
            if m:
                self.position_record(i, ln, m, section, postype, pulse_seen)
                continue
            if not ln.startswith("/"):
                self.add("HDR-RECORD", i, ln, "not a header record or position record")
                continue
            tag, _, value = ln.partition(" ")
            seen.append((tag, i))
            if tag == "//POS":
                section = "pos"
            elif tag == "//INST":
                section = "inst"
            if tag in ("/JOB", "//POS", "//INST", "///PULSE") and value:
                self.add("HDR-RECORD", i, ln, f"{tag} takes no value")
            if tag == "//NAME":
                self.name = value
                self.job_name(i, ln, value, "NAME-LENGTH", "NAME-CHARS", "NAME-PENDANT")
            elif tag == "///FOLDERNAME":
                self.folder_record(i, ln, value, seen)
            elif tag == "///NPOS":
                if re.fullmatch(r"\d+(,\d+){5}", value):
                    self.npos = [int(v) for v in value.split(",")]
                else:
                    self.add("NPOS-FORMAT", i, ln, "expected six comma-separated counts")
            elif tag == "///TOOL":
                if not (re.fullmatch(r"\d+", value) and int(value) <= 63):
                    self.add("TOOL-RECORD", i, ln, f"tool {value!r}")
            elif tag == "///POSTYPE":
                postype = value
                if value != "PULSE":
                    self.add("POS-TYPE", i, ln, f"position type {value!r} has no ground truth")
            elif tag == "///PULSE":
                pulse_seen = True
            elif tag == "///DATE":
                self.date_record(i, ln, value)
            elif tag == "///COMM":
                if len(value) > 32:
                    self.add("COMM-LENGTH", i, ln, f"{len(value)} characters")
            elif tag == "///ATTR":
                flags = value.split(",") if value else []
                if not flags or any(not re.fullmatch(r"[A-Z]{2}", f) for f in flags):
                    self.add("ATTR-RECORD", i, ln, f"attribute {value!r}")
                elif set(flags) - _ATTR_SEEN:
                    self.add("ATTR-UNSEEN", i, ln, f"flag(s) {sorted(set(flags) - _ATTR_SEEN)}")
            elif tag == "///GROUP1":
                self.groups = value.split(",") if value else []
                unknown = [g for g in self.groups if g not in self.controller.groups]
                if not self.groups or unknown:
                    self.add("GROUP-RECORD", i, ln,
                             f"group(s) {unknown or value!r} not on the {self.controller.name.upper()} "
                             f"controller ({', '.join(self.controller.groups)})")
            elif tag == "///LVARS":
                if re.fullmatch(r"\d+(,\d+){7}", value):
                    self.lvars = [int(v) for v in value.split(",")]
                else:
                    self.add("LVARS-RECORD", i, ln, "expected eight comma-separated counts")
            elif tag in _HDR_KNOWN_UNSEEN:
                self.add("HDR-UNSEEN", i, ln, f"{tag} is in no ground-truth job")
            elif tag not in _HDR_ORDER + _POS_HDR:
                self.add("HDR-UNSEEN", i, ln, f"unknown record {tag}")
        self.header_order(header, seen)
        self.position_counts(header)

    def job_name(self, i, ln, name, length_rule, chars_rule, style_rule):
        if not 1 <= len(name) <= 32:
            self.add(length_rule, i, ln, f"{len(name)} characters")
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in name):
            self.add(chars_rule, i, ln, f"whitespace/control character in {name!r}")
        elif name and not _JOBNAME_OK.fullmatch(name) and style_rule:
            bad = sorted({c for c in name if not _JOBNAME_OK.fullmatch(c)})
            self.add(style_rule, i, ln, f"character(s) {''.join(bad)!r} cannot be typed as a job name")

    def folder_record(self, i, ln, value, seen):
        if not 1 <= len(value) <= 32 or any(c.isspace() or ord(c) < 32 for c in value):
            self.add("FOLDER-LENGTH", i, ln, f"folder {value!r} ({len(value)} characters)")
        if len(seen) != 3 or seen[1][0] != "//NAME":
            self.add("FOLDER-STYLE", i, ln, "not on the line after //NAME")
        if value == "NONE":
            self.add("FOLDER-STYLE", i, ln, "a job in NONE carries no ///FOLDERNAME line")
        elif not re.fullmatch(r"[A-Z0-9_\-]*", value):
            self.add("FOLDER-STYLE", i, ln, f"folder name {value!r} outside A-Z 0-9 _ -")

    def date_record(self, i, ln, value):
        m = re.fullmatch(r"(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2})(:\d{2})?", value)
        try:
            if m is None:
                raise ValueError
            datetime(*(int(g) for g in m.groups()[:5]))
        except ValueError:
            self.add("DATE-TIME", i, ln, "needs a valid 'YYYY/MM/DD HH:MM'"
                     + (" (date-only)" if re.fullmatch(r"\d{4}/\d{2}/\d{2}", value) else ""))
            return
        if m.group(6):
            self.add("DATE-FORM", i, ln, "seconds in ///DATE")

    def position_record(self, i, ln, m, section, postype, pulse_seen):
        kind, idx, values = m.group(1), int(m.group(2)), m.group(3)
        if section != "pos":
            self.add("POS-RECORD", i, ln, "position record outside //POS")
            return
        if idx in self.records[kind]:
            self.add("POS-RECORD", i, ln, f"duplicate record {kind}{idx:05d}")
            return
        self.records[kind][idx] = i
        if postype not in (None, "PULSE"):
            return
        if not pulse_seen:
            self.add("POS-RECORD", i, ln, "record before ///POSTYPE PULSE + ///PULSE")
        parts = values.split(",")
        if not all(re.fullmatch(r"-?\d+", p) for p in parts):
            self.add("POS-RECORD", i, ln, "PULSE values must be integers")
            return
        group = "RB1" if kind in ("C", "P") else "ST1" if kind in ("EC", "EX") else "BS1"
        axes = self.controller.groups.get(group)
        if axes is not None and len(parts) != axes:
            self.add("POS-RECORD", i, ln, f"{len(parts)} values; {group} has {axes} axes")

    def header_order(self, header, seen):
        tags = [t for t, _ in seen]
        if not header or header[0] != "/JOB":
            self.add("HDR-MISSING", 1, header[0] if header else "", "line 1 must be /JOB")
        if len(header) < 2 or not header[1].startswith("//NAME"):
            self.add("HDR-MISSING", 2, header[1] if len(header) > 1 else "", "line 2 must be //NAME")
        for need in ("/JOB", "//NAME", "//POS", "///NPOS", "//INST", "///DATE", "///ATTR"):
            n = tags.count(need)
            if n == 0:
                self.add("HDR-MISSING", 0, "", f"no {need} record")
            elif n > 1:
                self.add("HDR-RECORD", dict(seen)[need], need, f"{n} {need} records")
        if self.npos and any(self.npos) and "///POSTYPE" not in tags:
            self.add("POS-RECORD", 0, "", "positions without ///POSTYPE / ///PULSE")
        if self.npos and any(self.npos) and "///TOOL" not in tags:
            self.add("HDR-ORDER", 0, "", "positions without a ///TOOL record")
        ordered = [(t, ln) for t, ln in seen if t in _HDR_ORDER]
        rank = [_HDR_ORDER.index(t) for t, _ in ordered]
        for (t, ln), r, prev in zip(ordered[1:], rank[1:], rank):
            if r < prev:
                self.add("HDR-ORDER", ln, t, f"{t} after {_HDR_ORDER[prev]}")
        if "//POS" in tags and "//INST" in tags:
            pos_at, inst_at = dict(seen)["//POS"], dict(seen)["//INST"]
            for t, ln in seen:
                if t in _POS_HDR and not pos_at < ln < inst_at:
                    self.add("HDR-RECORD", ln, t, f"{t} outside the //POS section")

    def position_counts(self, header):
        counts = [len(self.records[k]) for k in _POS_KINDS]
        if self.npos is not None and counts != self.npos:
            self.add("NPOS-COUNT", next((i for i, ln in enumerate(header, 1)
                                         if ln.startswith("///NPOS")), 0),
                     ",".join(map(str, self.npos)),
                     f"records are {','.join(map(str, counts))} (C,BC,EC,P,BP,EX)")
        for kind in ("C", "BC", "EC"):
            recs = self.records[kind]
            idx = list(recs)
            if idx != list(range(len(idx))):
                self.add("POS-NUMBERING", recs[idx[0]] if idx else 0, kind,
                         f"{kind} records numbered {idx[:3]}... not 0..{len(idx) - 1}")
        has_station = "ST1" in self.groups
        for kind in ("EC", "EX"):
            if self.records[kind] and not has_station:
                first = min(self.records[kind].values())
                self.add("STATION-TAG", first, kind, f"{kind} records without ST1 in ///GROUP1")


    def instructions(self, nop: int):
        lines = self.lines
        try:
            end = lines.index("END", nop)
        except ValueError:
            end = None
            self.add("NOP-END", 0, "", "no END line")
        stop = len(lines) if end is None else end
        for j in range(stop + 1, len(lines)):
            if lines[j]:
                self.add("AFTER-END", j + 1, lines[j], "text after END")
                break
        self.labels: set[str] = set()
        self.jumps: list[tuple[int, str, str]] = []
        self.steps: list[tuple[int, dict]] = []
        self.has_moves = False
        stack: list[list] = []
        steps = others = 0
        for j in range(nop + 1, stop):
            i, ln = j + 1, lines[j]
            if ln == "":
                continue
            if ln[0] == " ":
                self.add("INDENT-SPACE", i, ln, "leading space (the controller indents with TAB)")
            body = ln.lstrip("\t").lstrip(" ")
            kind = "comment" if body.startswith("'") else "label" if body.startswith("*") else "instr"
            word = body.split(" ", 1)[0] if kind == "instr" else ""
            depth = len(stack)
            if word in ("ELSEIFEXP", "ELSE", "ENDIF", "CASE", "DEFAULT", "ENDSWITCH", "ENDWHILE", "NEXT"):
                depth -= 1
            self.indent(i, ln, max(depth, 0), kind)
            if word in _MOTION:
                steps += 1
            else:
                others += 1
            if kind == "comment":
                if len(body) - 1 > 32:
                    self.add("COMMENT-LENGTH", i, ln, f"{len(body) - 1} characters after the '")
                continue
            if kind == "label":
                name = body[1:]
                if not 1 <= len(name) <= 8 or " " in name:
                    self.add("LABEL-FORM", i, ln, f"label {name!r}")
                self.labels.add(name)
                continue
            if body != body.rstrip():
                self.add("TRAILING-SPACE", i, ln, "trailing whitespace")
            self.block(i, ln, word, stack)
            self.instruction(i, ln, body.rstrip())
        if stack:
            kind, at, _ = stack[-1]
            self.add("BLOCK-STRUCTURE", at, lines[at - 1], f"{kind} never closed")
        if steps > _MAX_STEPS or others > _MAX_INSTRUCTIONS:
            self.add("JOB-SIZE", 0, "", f"{steps} steps, {others} other instructions")
        for i, ln, label in self.jumps:
            if label not in self.labels:
                self.add("LABEL-UNDEFINED", i, ln, f"no *{label} in this job")
        self.position_use()

    def indent(self, i, ln, depth, kind):
        lead = ln[:len(ln) - len(ln.lstrip("\t "))]
        want = "\t" * depth + (" " if depth and kind == "instr" else "")
        if lead != want and not lead.startswith(" "):
            self.add("INDENT-FORM", i, ln, f"indent {lead!r}, block level {depth} wants {want!r}")

    def block(self, i, ln, word, stack):
        def top(*kinds):
            return bool(stack) and stack[-1][0] in kinds

        if word in ("IFTHENEXP", "SWITCH", "WHILEEXP", "FOR"):
            stack.append([{"IFTHENEXP": "IF", "WHILEEXP": "WHILE"}.get(word, word), i, False])
            if len(stack) > 10:
                self.add("BLOCK-DEPTH", i, ln, f"nesting level {len(stack)}")
        elif word in ("ELSEIFEXP", "ELSE"):
            if not top("IF"):
                self.add("BLOCK-STRUCTURE", i, ln, f"{word} outside IFTHENEXP..ENDIF")
            elif stack[-1][2]:
                self.add("BLOCK-STRUCTURE", i, ln, f"{word} after ELSE")
            elif word == "ELSE":
                stack[-1][2] = True
        elif word in ("CASE", "DEFAULT"):
            if not top("SWITCH"):
                self.add("BLOCK-STRUCTURE", i, ln, f"{word} outside SWITCH..ENDSWITCH")
        else:
            closes = {"ENDIF": "IF", "ENDSWITCH": "SWITCH", "ENDWHILE": "WHILE", "NEXT": "FOR"}
            if word in closes:
                if top(closes[word]):
                    stack.pop()
                else:
                    self.add("BLOCK-STRUCTURE", i, ln, f"{word} without its opening instruction")

    def instruction(self, i, ln, body):
        strings = re.findall(r'"([^"]*)"', body)
        code = re.sub(r'"[^"]*"', '""', body)
        if '"' in code.replace('""', ""):
            self.add("TAG-UNKNOWN", i, ln, "unterminated string")
        step = re.search(r"\s//(.*)$", code)
        if step:
            if len(step.group(1)) > 32:
                self.add("STEP-COMMENT", i, ln, f"{len(step.group(1))} characters")
            code = code[:step.start()].rstrip()
        word, _, rest = code.partition(" ")
        if word == "COMM":
            inner = rest.strip().split(" ", 1)[0]
            if inner not in _SEEN | _MANUAL:
                self.add("INSTR-UNKNOWN", i, ln, f"COMM of unknown instruction {inner!r}")
            return
        if word not in _SEEN and word not in _MANUAL:
            self.add("INSTR-UNKNOWN", i, ln, f"{word!r} is not an INFORM instruction")
            return
        if word in _MANUAL:
            self.add("INSTR-UNSEEN", i, ln, f"{word} appears in no ground-truth job")
        code = re.sub(r"JOB:\S+", "JOB:", code)
        self.variables(i, ln, code)
        refs = _POSREF_RE.findall(code)
        if refs and word not in _POS_USERS:
            self.add("POS-REF", i, ln, f"position record in a {word} instruction")
        elif refs:
            self.steps.append((i, {kind: int(idx) for kind, idx in refs}))
        self.has_moves |= word in _MOTION
        if word in _MOVES:
            self.move(i, ln, word, rest.split())
        elif word in ("ARCON", "ARCOF", "ARCSET"):
            self.arc(i, ln, word, rest.split())
        elif word == "WVON":
            m = re.fullmatch(r"WEV#\((.+)\)", rest)
            if m:
                self.number(i, ln, "WEV", m.group(1))
                if m.group(1) == "0":
                    self.add("VALUE-MANUAL", i, ln, "WEV#(0): the manual's range is 1-255")
            else:
                self.add("TAG-UNSEEN", i, ln, f"WVON {rest!r}: ground truth uses WEV#(n)")
        elif word == "WVOF" and rest:
            self.add("TAG-UNSEEN", i, ln, f"WVOF {rest!r}: ground truth uses bare WVOF")
        elif word == "TIMER":
            m = re.fullmatch(r"T=(\S+)", rest)
            if m:
                self.number(i, ln, "T", m.group(1), var=re.compile(r"L?I(?:\d{3}|\[[^\]]+\])"))
            else:
                self.add("TAG-UNKNOWN", i, ln, "TIMER takes exactly T=<time>")
        elif word in ("WAIT", "DOUT", "PULSE"):
            self.io(i, ln, word, rest)
        elif word in ("CALL", "JUMP"):
            self.call(i, ln, word, rest)
        elif word == "MSG":
            if not (re.fullmatch(r'""', rest) or _NUMVAR_RE.fullmatch(rest)
                    or re.fullmatch(r"L?S(?:\d{3}|\[[^\]]+\])", rest)):
                self.add("TAG-UNKNOWN", i, ln, "MSG takes one \"string\" or an S variable")
        elif word == "SETUALM":
            self.setualm(i, ln, rest)
        elif word == "SETE":
            m = re.fullmatch(r"(L?(?:P|BP|EX)(?:\d{3}|\[[^\]]+\])) \((\d+)\) (\S+)", rest)
            if not m:
                self.add("TAG-UNKNOWN", i, ln, "SETE <P|BP|EX var> (<element>) <D var|integer>")
            else:
                self.number(i, ln, "ELEMENT", m.group(2))
                if not (re.fullmatch(r"[+-]?\d+", m.group(3))
                        or re.fullmatch(r"L?D(?:\d{3}|\[[^\]]+\])", m.group(3))):
                    self.add("VALUE-RANGE", i, ln, f"SETE data {m.group(3)!r} is not a double-precision "
                             "integer constant or D variable", f"{_OPS} p.758; 3220[40] {_ERR}")
        elif word in ("INC", "DEC"):
            if not re.fullmatch(r"L?[BID](?:\d{3}|\[[^\]]+\])", rest):
                self.add("TAG-UNKNOWN", i, ln, f"{word} takes one B/I/D variable", f"{_OPS} p.756-757")
        elif word in ("NOP", "END", "ENDIF", "ELSE", "ENDSWITCH", "ENDWHILE", "CLS", "RET",
                      "SHCKRST", "PAUSE") and rest and not rest.startswith("IF"):
            self.add("TAG-UNKNOWN", i, ln, f"{word} takes no operand here")
        for s in strings:
            if word in ("MSG", "SETUALM", "PRINT") and len(s) > 32:
                self.add("STRING-LENGTH", i, ln, f"{len(s)}-character string in {word}")

    def variables(self, i, ln, code):
        share = self.controller.share
        for t, n in _GLOBAL_VAR.findall(code):
            limit = share["P" if t == "PX" else t]
            if int(n) >= limit:
                self.add("VAR-RANGE", i, ln, f"{t}{n}: the {self.controller.name.upper()} controller "
                         f"has {limit} {t} variables")
        for t, n in _LOCAL_VAR.findall(code):
            slot = _VAR_SLOT[t]
            have = self.lvars[slot] if self.lvars else 0
            if int(n) >= have:
                self.add("LVAR-RANGE", i, ln, f"L{t}{n} but ///LVARS declares {have} "
                         f"{_LVAR_ORDER[slot]} locals")

    def number(self, i, ln, key, token, var=_NUMVAR_RE, rule="VALUE-RANGE"):

        lo, hi, decimals, source = RANGES[key]
        if var is not None and var.fullmatch(token):
            return
        if not _NUM_RE.fullmatch(token):
            self.add("VALUE-RANGE", i, ln, f"{key}={token!r} is not a number", source)
            return
        value = float(token)
        if not lo <= value <= hi:
            self.add(rule, i, ln, f"{key}={token} outside {lo:g}..{hi:g}", source)
        places = len(token.split(".")[1]) if "." in token else 0
        if key == "DIS":
            if abs(value * 10 - round(value * 10)) > 1e-9:
                self.add("SRCH-DIS", i, ln, f"DIS={token} is not a whole 0.1 mm")
        elif decimals is not None and places != decimals:
            if decimals == 0:
                self.add("VALUE-RANGE", i, ln, f"{key}={token} must be an integer", source)
            else:
                self.add("VALUE-DECIMALS", i, ln, f"{key}={token}: ground truth writes {decimals} "
                         f"decimal{'s' if decimals > 1 else ''}")

    def move(self, i, ln, word, toks):
        k = 0
        targets = []
        while k < len(toks) and re.fullmatch(
                r"(?:C|BC|EC)\d{5}|L?(?:P|BP|EX)(?:\d{3}|\[[^\]]+\])|CHK", toks[k]):
            targets.append(toks[k])
            k += 1
        if not targets:
            self.add("TAG-UNKNOWN", i, ln, f"{word} without a position")
        kinds = [re.match(r"[A-Z]+", t).group(0).lstrip("L") for t in targets]
        station = "ST1" in self.groups
        robot = "RB1" in self.groups
        if ("EC" in kinds or "EX" in kinds) and not station:
            self.add("STATION-TAG", i, ln, "station position in a job without ST1")
        if "C" in kinds and station and robot and "EC" not in kinds:
            self.add("STATION-TAG", i, ln, "RB1+ST1 move without its EC station record")
        groups = _MOVE_TAGS[word]
        seen_groups = []
        while k < len(toks):
            tok = toks[k]
            name, eq, value = tok.partition("=")
            if name.startswith("+MOV"):
                self.add("TAG-UNSEEN", i, ln, f"{name}: coordinated forms have no ground truth")
                k += 1
                continue
            g = next((n for n, grp in enumerate(groups) if name in grp), None)
            if g is None:
                self.add("TAG-UNKNOWN", i, ln, f"{word} has no tag {name}")
                k += 1
                continue
            if seen_groups and g <= seen_groups[-1]:
                self.add("TAG-ORDER", i, ln, f"{name} out of order or repeated")
            seen_groups.append(g)
            if name not in _MOVE_TAGS_SEEN[word]:
                self.add("TAG-UNSEEN", i, ln, f"{word} {name} appears in no ground-truth job")
            k += 1
            if name == "SRCH":
                k = self.srch(i, ln, toks, k, targets)
            elif name == "UNTIL":
                cond = toks[k] if k < len(toks) else ""
                m = re.fullmatch(r"IN#\((.+)\)=(ON|OFF|L?B\S+)", cond)
                if m:
                    self.number(i, ln, "IO", m.group(1), var=re.compile(r"L?[BID]\d{3}"))
                else:
                    self.add("TAG-UNKNOWN", i, ln, f"UNTIL {cond!r}", f"{_INF} p.340")
                k += 1
            elif eq:
                var = re.compile(r"L?[BID](?:\d{3}|\[[^\]]+\])")
                self.number(i, ln, name, value, var=var)
            elif name in RANGES:
                self.add("TAG-UNKNOWN", i, ln, f"{name} needs a value")

    def srch(self, i, ln, toks, k, targets):
        cond = toks[k] if k < len(toks) else ""
        m = re.fullmatch(r"RIN#\((.+)\)=(ON|OFF|L?B\S+)", cond)
        if not m:
            self.add("TAG-UNKNOWN", i, ln, f"SRCH {cond!r}: expected RIN#(n)=ON|OFF", "178657-1CD p.15-16")
            return k + 1
        self.number(i, ln, "RIN", m.group(1), var=re.compile(r"L?[BID](?:\d{3}|\[[^\]]+\])"))
        k += 1
        order = []
        while k < len(toks) and toks[k].split("=")[0] in ("T", "DIS"):
            name, _, value = toks[k].partition("=")
            order.append(name)
            var = re.compile(r"L?I(?:\d{3}|\[[^\]]+\])") if name == "T" else _NUMVAR_RE
            self.number(i, ln, name, value, var=var)
            k += 1
        if order not in ([], ["T"], ["DIS"], ["T", "DIS"]):
            self.add("TAG-ORDER", i, ln, f"SRCH tags {order}: ground truth writes T= then DIS=")
        if any(t.startswith("C") for t in targets):
            self.add("SRCH-TARGET", i, ln, "SRCH toward a position constant")
        return k

    def arc(self, i, ln, word, toks):
        key = "AEF" if word == "ARCOF" else "ASF"
        if not toks:
            if word == "ARCSET":
                self.add("TAG-UNKNOWN", i, ln, "ARCSET needs ASF# or CUSTOM", "186973-1CD p.74")
            return
        m = re.fullmatch(rf"{key}#\((.+)\)", toks[0])
        if m:
            self.number(i, ln, key, m.group(1), var=re.compile(r"L?[BID]\d{3}"))
            rest = toks[1:]
            if word == "ARCSET" and rest and re.fullmatch(r"ACOND=[01]", rest[0]):
                rest = rest[1:]
            if rest:
                self.add("TAG-UNKNOWN", i, ln, f"{word} {key}# takes no further tag {rest[0]!r}",
                         f"{_INF} p.366-372; 186973-1CD p.36-75")
            return
        if toks[0] == "CUSTOM" and len(toks) > 1 and re.fullmatch(r"PROC#\(.+\)", toks[1]):
            return
        if toks[0].startswith(("WELD", "AC=", "AV=", "AVP=", "T=", "V=", "RETRY", "REPLAY", "ANTSTK",
                               "PROC#")):
            self.add("TAG-UNSEEN", i, ln, f"{word} {toks[0]}: ground truth uses {key}#(n) or CUSTOM")
            return
        self.add("TAG-UNKNOWN", i, ln, f"{word} {toks[0]!r}", f"{_INF} p.366-372; 186973-1CD p.36-75")

    def io(self, i, ln, word, rest):
        var = re.compile(r"L?[BID](?:\d{3}|\[[^\]]+\])")
        if word == "WAIT":
            m = re.fullmatch(r"(IN|OT|SIN|SOUT|IG|OG|IGH|OGH|IGU|OGU)#\((.+?)\)(=|<>)(\S+)( T=(\S+))?", rest)
            if not m:
                if not re.fullmatch(r"L?B\S+=\S+( T=\S+)?|FOREXPRESS .*", rest):
                    self.add("TAG-UNKNOWN", i, ln, f"WAIT {rest!r}", f"{_INF} p.54-55")
                return
            if m.group(1) in ("IN", "OT"):
                self.number(i, ln, "IO", m.group(2), var=var)
            if m.group(6) is not None:
                self.number(i, ln, "T", m.group(6), var=re.compile(r"L?I(?:\d{3}|\[[^\]]+\])"))
            return
        m = re.fullmatch(r"(OT|OG|OGH|OGU)#\((.+?)\)( (.+))?", rest)
        if not m:
            self.add("TAG-UNKNOWN", i, ln, f"{word} {rest!r}", f"{_INF} p.46-47, p.59")
            return
        if m.group(1) == "OT":
            self.number(i, ln, "IO", m.group(2), var=var)
        arg = m.group(4) or ""
        if word == "PULSE":
            t = re.fullmatch(r"T=(\S+)", arg)
            if arg and not t:
                self.add("TAG-UNKNOWN", i, ln, f"PULSE {arg!r}", f"{_INF} p.59")
            elif t:
                self.number(i, ln, "T", t.group(1), var=re.compile(r"L?I(?:\d{3}|\[[^\]]+\])"))
        elif m.group(1) == "OT" and not re.fullmatch(r"ON|OFF|INVERT|L?B(?:\d{3}|\[[^\]]+\])", arg):
            self.add("TAG-UNKNOWN", i, ln, f"DOUT OT# takes ON/OFF, INVERT or a B variable, got {arg!r}",
                     f"{_INF} p.47")

    def call(self, i, ln, word, rest):
        target, _, cond = rest.partition(" ")
        if target.startswith("JOB:"):
            name = target[4:]
            if not 1 <= len(name) <= 32 or any(c.isspace() or ord(c) < 32 for c in name):
                self.add("JOB-REF", i, ln, f"job name {name!r}")
            elif not _JOBNAME_OK.fullmatch(name):
                self.add("NAME-PENDANT", i, ln, f"called job {name!r} has characters the pendant cannot enter")
        elif word == "JUMP" and target.startswith("*"):
            label = target[1:]
            if not 1 <= len(label) <= 8:
                self.add("LABEL-FORM", i, ln, f"label {label!r}")
            self.jumps.append((i, ln, label))
        elif not re.fullmatch(r"LABEL:|IG#\(.+\)|L?[BIDS](?:\d{3}|\[[^\]]+\])|QUE|JET#\(.+\)", target):
            self.add("TAG-UNKNOWN", i, ln, f"{word} {target!r}", f"{_INF} p.75-80")
        if cond and not re.match(r"(IF|IFEXPRESS) |LB\d{3}$|B\d{3}$|ARGF|UF#", cond):
            self.add("TAG-UNKNOWN", i, ln, f"{word} ... {cond!r}", f"{_INF} p.75-80")

    def setualm(self, i, ln, rest):
        m = re.fullmatch(r'(\S+)( "")? (\S+)( SMODE=(\S+))?', rest)
        if not m:
            self.add("TAG-UNKNOWN", i, ln, "SETUALM <8000-8999> [\"name\"] <subcode> [SMODE=n]",
                     f"{_INF} p.114-115")
            return
        self.number(i, ln, "ALARM", m.group(1), var=re.compile(r"L?I(?:\d{3}|\[[^\]]+\])"))
        self.number(i, ln, "SUBCODE", m.group(3), var=re.compile(r"L?B(?:\d{3}|\[[^\]]+\])"))
        if m.group(5) is not None:
            self.number(i, ln, "SMODE", m.group(5), var=re.compile(r"L?B(?:\d{3}|\[[^\]]+\])"))

    def position_use(self):

        for kind in ("C", "BC", "EC"):
            recs, first_use, last = self.records[kind], {}, -1
            for at, refs in self.steps:
                if kind not in refs:
                    continue
                idx = refs[kind]
                if idx not in recs:
                    self.add("POS-REF", at, self.lines[at - 1], f"{kind}{idx:05d} has no record in //POS")
                elif idx in first_use:
                    self.add("C-REUSE", at, self.lines[at - 1],
                             f"{kind}{idx:05d} already used on line {first_use[idx]}")
                    continue
                elif idx < last:
                    self.add("POS-ORDER", at, self.lines[at - 1],
                             f"{kind}{idx:05d} after {kind}{last:05d}")
                first_use.setdefault(idx, at)
                last = max(last, idx)
            for idx, at in sorted(recs.items()):
                if idx not in first_use:
                    self.add("C-UNUSED", at, self.lines[at - 1], f"{kind}{idx:05d} is used by no move")
        for at, refs in self.steps:
            if "C" in refs and "EC" in refs and refs["C"] != refs["EC"]:
                self.add("POS-ORDER", at, self.lines[at - 1],
                         f"C{refs['C']:05d} moves with EC{refs['EC']:05d}")
        if self.has_moves and not self.groups:
            self.add("GROUP-RECORD", 0, "", "moves but no ///GROUP1 record")


def _controller(controller) -> Controller:
    if isinstance(controller, Controller):
        return controller
    try:
        return CONTROLLERS[str(controller).lower()]
    except KeyError:
        raise ValueError(f"controller must be one of {sorted(CONTROLLERS)}, got {controller!r}") from None


def lint_job(job, *, controller="lc") -> list[Finding]:

    findings = _Lint(job, _controller(controller)).run()
    return sorted(findings, key=lambda f: (f.line, f.rule))


def lint_file(path, *, controller="lc") -> list[Finding]:
    return lint_job(Path(path).read_bytes(), controller=controller)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m waam_pipeline.inform_lint",
                                     description="Strict INFORM (.JBI) lint: what the YRC1000 refuses to load, and where a\njob departs from every job the cells' own controllers wrote.")
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--controller", default="lc", choices=sorted(CONTROLLERS))
    parser.add_argument("--strict", action="store_true", help="exit 1 on STYLE findings too")
    parser.add_argument("--rules", action="store_true", help="print the rule table and exit")
    args = parser.parse_args(argv)
    if args.rules:
        for r in _RULE_LIST:
            print(f"{r.id:16} {r.severity:10} {r.summary}\n{'':28}source: {r.source}")
        return 0
    if not args.files:
        parser.error("no files")
    failed = False
    for path in args.files:
        findings = lint_file(path, controller=args.controller)
        alarms = sum(f.severity == LOAD_ALARM for f in findings)
        print(f"{path}: {alarms} LOAD-ALARM, {len(findings) - alarms} STYLE")
        for f in findings:
            print(f"  {f}")
        failed |= bool(alarms) or (args.strict and bool(findings))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
