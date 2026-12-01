from __future__ import annotations

import hashlib
import re

from . import cell_arc_log, cell_thermal
from .backends.jbi_read import read_jbi


def _instruction_key(lines):


    result = []
    for line in lines:
        if line.startswith("MOVL ") and " SRCH " in line:
            line = re.sub(r"\bDIS=(\d+)(?:\.(\d+))?(?= |$)",
                          lambda m: "DIS=" + m[1] + ("." + m[2].rstrip("0") if m[2] and m[2].rstrip("0") else ""), line)
        result.append(line)
    return result


def continuation(previous: dict, current: dict, *, last_arc_off: int, instructions: list[str]) -> bool:

    before, after = previous['trace'], current['trace']
    if not previous.get('job_verified') or not current.get('job_verified'):
        return False
    if not before or not after or previous.get('end_reason') != 'stopped':
        return False
    if previous.get('ended_at') is None or previous['ended_at'] > current['started_at']:
        return False
    if current.get('arc_on_s') != 0 or current.get('any_arc'):
        return False
    if before[-1]['running'] != 0:
        return False


    if any(part.get('alarm') or any(s.get('alarm') for s in part['trace']) for part in (previous, current)):
        after_temperature = None
        for i, text in enumerate(instructions):
            if text == 'MSG "READ TEMP 2 THEN PRESS START"':
                after_temperature = next((j for j in range(i + 1, min(i + 5, len(instructions)))
                                          if instructions[j] == 'PAUSE'), None)
        sense_start = next((i for i, text in enumerate(instructions)
                            if after_temperature is not None and i > max(after_temperature, last_arc_off)
                            and text.startswith('MOVL ') and ' SRCH ' in text), None)
        if sense_start is None:
            return False
        for part in (previous, current):
            if not part.get('alarm') and not any(s.get('alarm') for s in part['trace']):
                continue
            alarms = part.get('alarm_lines')
            if not isinstance(alarms, list) or not alarms or any(
                    type(line) is not int or not sense_start <= line < len(instructions) for line in alarms):
                return False
    for trace in (before, after):
        lines = [s['line'] for s in trace]
        if any(type(x) is not int or not 0 <= x < len(instructions) for x in lines):
            return False
        if any(b < a for a, b in zip(lines, lines[1:])):
            return False
    left, right = before[-1]['line'], after[0]['line']
    if left < last_arc_off or right < left or right >= len(instructions):
        return False


    if any((x.split() or [''])[0] in ('JUMP', 'RET', 'END', 'ARCON') for x in instructions[left:right]):
        return False
    return True


def groups(connection, run_id: str, job: str, first: str, last: str, instructions: list[str]) -> dict:


    arc_off = [i for i, text in enumerate(instructions) if text.startswith('ARCOF')]
    if not arc_off:
        return {}
    recordings = connection.execute(
        'SELECT id, run_key, job, main_job, started_at, ended_at, end_reason, arc_on_s '
        'FROM runs WHERE runlog_run_id = ? ORDER BY started_at, run_key', (run_id,)).fetchall()
    result, previous = {}, None
    for row in recordings:
        if str(row['main_job'] or row['job']).upper() != job.upper():
            continue
        started = cell_thermal._db_iso(row['started_at'])
        ended = cell_thermal._db_iso(row['ended_at']) if row['ended_at'] else None
        if started >= last or ended is not None and ended < first:
            continue
        samples = [dict(s) for s in connection.execute(
            'SELECT at, job, line, running, arc_on, alarm FROM samples '
            'WHERE run_id = ? AND at >= ? AND at < ? ORDER BY at, seq', (row['id'], first, last))]
        trace = [s for s in samples if str(s['job']).upper() == job.upper()]

        if any(type(s['line']) is not int for s in trace):
            trace = []
        snapshots = connection.execute(
            'SELECT rf.sha256, f.content FROM run_files rf JOIN files f ON f.sha256 = rf.sha256 '
            'WHERE rf.run_id = ? AND rf.path = ?', (row['id'], 'JOB/' + job.upper() + '.JBI')).fetchall()
        verified = bool(snapshots)
        for snapshot in snapshots:
            body = bytes(snapshot['content'])
            if hashlib.sha256(body).hexdigest() != snapshot['sha256']:
                verified = False
                break
            try:
                captured = read_jbi(body.decode('ascii')).instructions
            except (ValueError, UnicodeError):
                verified = False
                break
            if _instruction_key(captured) != _instruction_key(instructions):
                verified = False
                break
        current = dict(row)
        current['job_verified'] = verified
        current.update(started_at=started, ended_at=ended, trace=trace,
                       any_arc=any(s['arc_on'] for s in samples), alarm=any(s['alarm'] for s in samples),
                       alarm_lines=[s['line'] if str(s['job']).upper() == job.upper() else None
                                    for s in samples if s['alarm']])
        key = row['run_key']
        group, group_started = key, started
        if previous and continuation(previous, current, last_arc_off=arc_off[-1], instructions=instructions):
            group, group_started = result[previous['run_key']]
        result[key] = (group, group_started)
        previous = current
    return result


def load(saves, run_id, job, first, last, instructions):
    with cell_arc_log._LOCK, cell_arc_log._database(saves, read_only=True) as connection:
        return groups(connection, run_id, job, first, last, instructions)
