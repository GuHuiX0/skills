#!/usr/bin/env python3
"""Logscope | Interactive OpenShift and Spring Boot log viewer. Python 3.6+."""
import argparse
import codecs
import collections
import bisect
import io
import json
import os
import queue
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import unicodedata

# Optional local shortcuts. Set namespace and (if needed) context for each.
# An empty context uses the context captured at startup. Never put tokens here.
PROFILES = {
    "SIT": ("", ""),
    "UAT": ("", ""),
}

MAX_EVENT = 256 * 1024
MAX_CHARS = 16 * 1024 * 1024
MAX_PODS = 6
WINDOWS = os.name == "nt"
ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)')
UNSAFE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]')
ISO = r'\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?'
OC_STAMP = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) (.*)$')
STAMP = re.compile(r'^\s*\[?(' + ISO + r'|\d\d:\d\d:\d\d(?:[.,]\d+)?)\]?')
LEVEL = re.compile(r'\b(TRACE|DEBUG|INFO|NOTICE|WARN(?:ING)?|ERROR|FATAL|SEVERE|CRITICAL)\b', re.I)
PROBLEM = re.compile(r'(?:\b\w*(?:Exception|Error)\b|\bCaused by:|\bTraceback \(most recent call last\))', re.I)
FRAME = re.compile(r'^\s*(?:at\s+\S+\(|Caused by:|Suppressed:|\.{3} \d+ (?:more|common)|Wrapped by:|File ".+", line \d+|Exception in thread )')
EXCLASS = re.compile(r'^\s*(?:(?:Caused by|Suppressed|Wrapped by):\s*)?([\w.$]+(?:Exception|Error)|Exception|Error)(?::|$)')
IDKEY = re.compile(r'''(?ix)(?<!\w)["']?((?:x[-_])?(?:b3[-_])?(?:trace|correlation|transaction|request|span)[-_.]?id|traceparent|tid|cid)["']?\s*[:=]\s*["']?([a-z0-9_./:+-]{3,200})''')
BRACKET = re.compile(r'\[([^\]\r\n]{1,300})\]')
HEXID = re.compile(r'^[0-9a-fA-F]{12,64}$|^[\da-fA-F]{8}-(?:[\da-fA-F]{4}-){3}[\da-fA-F]{12}$')
NAME = re.compile(r'^[a-z0-9](?:[-.a-z0-9]*[a-z0-9])?$')
SPRING = re.compile(
    r'^\s*(' + ISO + r')\s+(?:-\s*)?([A-Z]+)\s+\[([^\]]*)\]\s*(\d*)\s*'
    r'---\s*\[([^\]]*)\]\s*([^:]+):\s*(\d+|\?)\s*:\s?(.*)$')
MDC = ('app', 'traceId', 'spanId', 'authId', 'bizId')
FIELDS = {k.lower(): k for k in MDC + ('pid', 'thread', 'logger', 'line', 'pod', 'level', 'time', 'msg')}
FIELDS.update(trace='traceId', span='spanId', biz='bizId', auth='authId', service='app')


def clean(text):
    return UNSAFE.sub('', ANSI.sub('', text)).replace('\t', '    ')


def normalize(level):
    s = str(level).upper()
    return {"WARNING": "WARN", "SEVERE": "ERROR", "CRITICAL": "FATAL"}.get(s, s)


def ids_in(text):
    pairs = []
    for m in IDKEY.finditer(text):
        key, value = m.groups()
        if value.lower() in ("null", "none", "unknown", "undefined", "---"):
            continue
        if key.lower() == 'traceparent' and len(value.split('-')) >= 3:
            value = value.split('-')[1]
        pairs.append((key, value))
    for group in BRACKET.findall(text[:1800]):
        cols = [s.strip() for s in re.split('[,\\s]+', group)]
        if len(cols) in (2, 3, 4) and HEXID.match(cols[-1]) and HEXID.match(cols[-2]):
            pairs.extend([("traceId", cols[-2]), ("spanId", cols[-1])])
        elif len(cols) >= 3 and cols[1] and HEXID.match(cols[1]):
            pairs.append(("traceId", cols[1]))
        elif len(cols) == 1 and HEXID.match(cols[0]):
            pairs.append(("id", cols[0]))
    result = {}
    order = ['trace', 'correlation', 'transaction', 'request', 'tid', 'cid', 'id', 'span']
    for k, v in sorted(pairs, key=lambda p: next((i for i, a in enumerate(order) if a in p[0].lower()), 99)):
        if v not in result:
            result[v] = k
    return list(result.items())


def split_line(raw):
    s = clean(raw.rstrip('\r\n'))
    m = OC_STAMP.match(s)
    # A Spring timestamp can also end in Z. Keep the application prefix
    # separate from the optional timestamp added by oc.
    return (s, m[1], m[2]) if m else (s, "", s)


def classify(s):
    t = s.lstrip()
    if STAMP.match(s) or LEVEL.match(t) or t.startswith('{'):
        return False
    return bool(FRAME.match(s) or EXCLASS.match(s) or not t or s[:1].isspace())


def short_time(stamp):
    m = re.search(r'\d\d:\d\d:\d\d(?:[.,]\d+)?', str(stamp))
    return m[0][:12].replace(',', '.') if m else ''


def json_fields(body):
    try:
        obj = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(obj, dict):
        return {}
    return obj


def from_keys(obj, *names):
    for key in names:
        val = obj.get(key)
        if isinstance(val, (str, float, int)) and val != "":
            return str(val)
    return ""


class Event:
    def __init__(self, num, src, line, outer, body):
        self.num, self.src = num, src
        self.raw, self.body, self.lines = line, body, 1
        self.mark = False
        self.fields = {}
        self.level, self.logger, self.stack = '', '', ''
        self.is_json = False
        self.cause = ''
        self.issue = False
        self.stamp = outer
        self.oc_time = outer
        self.order = outer.rstrip('Z') if outer else ''
        boot = SPRING.match(body)
        obj = json_fields(body) if body.lstrip().startswith('{') else {}
        if boot:
            self.stamp, level, mdc, pid, thread, logger, line_no, self.msg = boot.groups()
            self.level = normalize(level)
            self.logger = logger.strip()
            self.fields.update(zip(MDC, (v.strip() for v in mdc.split(','))))
            self.fields.update(pid=pid, thread=thread.strip(), line=line_no)
        elif obj:
            self.is_json = True
            self.stamp = from_keys(obj, '@timestamp', 'timestamp', 'time', 'ts') or outer
            self.level = normalize(from_keys(obj, 'level', 'severity', 'log.level', 'logLevel', 'levelname'))
            self.logger = clean(from_keys(obj, 'logger_name', 'logger', 'log.logger'))
            for key in MDC + ('thread', 'line', 'pid'):
                for origin in (obj, obj.get('mdc'), obj.get('MDC')):
                    if isinstance(origin, dict) and from_keys(origin, key):
                        self.fields[key] = clean(from_keys(origin, key))
                        break
            if not self.fields.get('app'):
                self.fields['app'] = clean(from_keys(obj, 'service.name', 'service', 'application'))
            self.msg = clean(from_keys(obj, 'message', 'msg', 'log', 'short_message')) or body
            self.stack = clean(from_keys(obj, 'stack_trace', 'stackTrace', 'exception', 'error.stack_trace', 'stacktrace'))
            if isinstance(obj.get('error'), dict):
                self.stack = self.stack or clean(from_keys(obj['error'], 'stack_trace', 'stack', 'message'))
        else:
            stamp = STAMP.match(body)
            if stamp:
                self.stamp = stamp[1]
            desc = body[stamp.end():].lstrip() if stamp else body
            lv = LEVEL.search(desc[:180])
            if lv:
                self.level = normalize(lv[1])
            head, sep, msg = desc.partition(" : ")
            if sep and (lv or stamp):
                self.logger = head.split()[-1] if head.split() else ''
                self.msg = msg
            else:
                self.msg = desc[lv.end():].lstrip(' :-|') if lv and lv.start() < 3 else desc
            self.msg = self.msg or desc or body
        if not boot:
            for v, k in ids_in(body[:16000]):
                canonical = re.sub('[-_.]', '', k.lower())
                target = next((name for name in MDC[1:] if canonical.endswith(name.lower())), None)
                if target:
                    self.fields.setdefault(target, v)
                elif canonical in ('traceparent', 'tid', 'id'):
                    self.fields.setdefault('traceId', v)
                elif canonical.endswith(('requestid', 'correlationid', 'transactionid', 'cid')):
                    self.fields.setdefault('requestId', v)
        self.trace = self.fields.get('traceId') or self.fields.get('requestId') or ''
        self.stamp = clean(self.stamp)
        self.time = short_time(self.stamp)
        self.level = self.level if self.level in ('TRACE','DEBUG','INFO','NOTICE','WARN','ERROR','FATAL') else 'OTHER'
        self.fields.update(logger=self.logger, pod=src, time=self.stamp, msg=self.msg)
        self.issue = self.level in ('ERROR', 'FATAL', 'WARN')
        self.examine(self.msg + '\n' + self.stack)
        self.fields['level'] = self.level
        if self.is_json and not self.issue:
            self.issue = bool(obj.get('error') or obj.get('exception') or self.stack)
        self._search = None

    def examine(self, text):
        if PROBLEM.search(text) or FRAME.match(text):
            self.issue = True
            for line in text.splitlines():
                if EXCLASS.match(line) or line.strip().startswith("Caused by:"):
                    self.cause = line.strip()
            if self.level == 'OTHER':
                self.level = 'ERROR'

    def append(self, line, body):
        self.lines += 1
        self.raw += '\n' + line
        self.body += '\n' + body
        self.stack += ('\n' if self.stack else '') + body
        self.examine(body)
        self.fields['level'] = self.level
        self._search = None

    def searchable(self):
        if self._search is None:
            self._search = (self.src + '\n' + self.raw + ('\n' + self.msg + '\n' + self.stack if self.is_json else '')).casefold()
        return self._search

    def reason(self):
        for line in (self.cause, self.msg):
            m = re.search(r'([\w$]+(?:Exception|Error))\b', line)
            if m:
                return m[1]
        return re.sub(r'\b(?:[a-fA-F0-9-]{8,}|\d+)\b', '#', self.msg.split('\n')[0])[:90] or self.level


class History:
    def __init__(self, limit):
        self.limit = limit
        self.rows = collections.OrderedDict()
        self.last = {}
        self.size = self.serial = self.evicted = self.splits = 0

    def push(self, src, raw):
        line, outer, body = split_line(raw)
        old = self.last.get(src)
        # Logback's %wEx may print a blank separator before a throwable.
        # An oc timestamp on that line must not detach it from its event.
        if old and old.num in self.rows and classify(body):
            if len(old.raw) + len(line) < MAX_EVENT and old.lines < 2000:
                old.append(line, body)
                self.size += len(line) + 1
                self.trim()
                return old
            self.splits += 1
        if not body.strip():
            return None
        self.serial += 1
        e = Event(self.serial, src, line, outer, body)
        self.size += len(line)
        self.rows[e.num] = self.last[src] = e
        self.trim()
        return e

    def trim(self):
        while len(self.rows) > self.limit or (self.size > MAX_CHARS and len(self.rows) > 1):
            _, e = self.rows.popitem(last=False)
            self.size -= len(e.raw)
            if self.last.get(e.src) is e:
                del self.last[e.src]
            self.evicted += 1


MODES = ('ALL', 'ISSUES', 'ERROR+', 'WARN', 'BOOKMARKS')
TOKEN = re.compile(r'(-?)"([^"]+)"|(\S+)')


class Filter:
    def __init__(self, query='', mode='ALL', trace='', group=''):
        self.query, self.mode, self.trace, self.group = query, mode, trace, group
        self.yes, self.no, self.tests = [], [], []
        for minus, quoted, word in TOKEN.findall(query):
            token = quoted or word
            neg = minus or (not quoted and word.startswith('-') and len(word) > 1)
            value = (word[1:] if neg and not quoted else token).casefold()
            m = re.match(r'^([a-z]+)([=:])(.+)$', value)
            if not quoted and m and m[1] in FIELDS:
                self.tests.append((FIELDS[m[1]], m[2], m[3], neg))
            else:
                (self.no if neg else self.yes).append(value)

    def accepts(self, e):
        if self.mode == "ISSUES" and not e.issue:
            return False
        if self.mode == "ERROR+" and e.level not in ("ERROR", "FATAL") and not (e.issue and e.level != 'WARN'):
            return False
        if self.mode == "WARN" and e.level != "WARN":
            return False
        if self.mode == "BOOKMARKS" and not e.mark:
            return False
        if self.trace and self.trace != e.trace:
            return False
        for key, op, expected, neg in self.tests:
            value = e.fields.get(key, '').casefold()
            if bool(neg) == (value == expected if op == '=' else expected in value):
                return False
        if self.group and self.group != e.reason():
            return False
        if self.yes or self.no:
            s = e.searchable()
            return all(t in s for t in self.yes) and not any(t in s for t in self.no)
        return True

    def label(self):
        suffix = [self.query, 'id=' + self.trace if self.trace else '', self.group]
        return self.mode + ''.join('  /  ' + part for part in suffix if part)


def demo():
    """Synthetic example, no oc or network required."""
    samples = [
        ('INFO', 'BatchController', 'POST /sync received'),
        ('DEBUG', 'AccessFilter', 'Request accepted for team 42'),
        ('INFO', 'StaffInfoReader', 'Cleaned List size 48612'),
        ('INFO', 'StaffInfoReader', 'Reading batch 12 of 48'),
        ('DEBUG', 'HttpClient', 'GET /directory/staff?offset=12000'),
        ('WARN', 'HttpClient', 'Directory request took 1840 ms'),
        ('INFO', 'RetryPolicy', 'Retry 1 of 2 after 200 ms'),
        ('INFO', 'BatchController', 'POST /sync received'),
        ('DEBUG', 'AccessFilter', 'Using cached permissions'),
        ('INFO', 'StaffInfoReader', 'Reading batch 13 of 48'),
        ('WARN', 'HttpClient', 'Directory request took 2050 ms'),
        ('INFO', 'RetryPolicy', 'Retry 2 of 2 after 400 ms'),
        ('ERROR', 'StaffInfoReader', 'Could not read batch 12'),
        ('WARN', 'BatchController', 'Batch 12 moved to retry queue'),
        ('INFO', 'BatchController', 'Accepted 1000 records for batch 13'),
        ('ERROR', 'StaffInfoReader', 'Could not read batch 14'),
        ('INFO', 'HealthCheck', 'Readiness UP'),
        ('INFO', 'BatchController', 'Next scheduled run at 03:15:00'),
    ]
    for i, (level, logger, msg) in enumerate(samples):
        alt = i in (7, 8, 9, 14, 15, 16, 17)
        mdc = ('abf09088a155810b,ac75a35eb65134ae,user-2,batch-13' if alt else
               '007b4d8dbdf02a280c760f854c7fa991,cf48c773a90c8198,user-1,batch-12')
        if i == 2:
            mdc = mdc.split('user')[0]
        yield ('2026-12-22 03:10:%02d.%03d - %5s [directory-api,%s] 1 --- [nio-8080-exec-%d] '
               'com.example.batch.%-22s :%d : %s' %
               (18+i, (81*i+9) % 1000, level, mdc, 2 if alt else 5, logger, 85 if 'Reader' in logger else 40+i, msg))
        if level == 'ERROR':
            yield 'org.example.BatchException: directory lookup failed'
            yield '\tat com.example.batch.StaffInfoReader.read(StaffInfoReader.java:85)'
            yield '\tat com.example.batch.BatchController.run(BatchController.java:52)'
            yield 'Caused by: java.net.SocketTimeoutException: Read timed out'
            yield '\tat java.base/sun.nio.ch.NioSocketImpl.timedRead(NioSocketImpl.java:288)'
            yield '\t... 12 common frames omitted'
    yield '{"@timestamp":"2026-12-22T03:10:38.318Z","level":"INFO","message":"Run finished","counts":{"ok":46,"retry":2}}'


def read_file(name, encoding):
    if name == '-':
        stream = sys.stdin.buffer
    else:
        stream = open(name, 'rb')
    with stream:
        if encoding == 'auto':
            encoding = 'utf-16' if stream.peek(2)[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) else 'utf-8-sig'
        with io.TextIOWrapper(stream, encoding=encoding, errors='replace') as reader:
            while True:
                line = reader.readline(MAX_EVENT)
                if not line:
                    break
                yield line


def validate(name, label):
    if not NAME.fullmatch(name):
        raise ValueError("Invalid " + label + " name")
    return name


def run_oc(args):
    try:
        res = subprocess.run(['oc'] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=18)
    except FileNotFoundError:
        raise ValueError("oc is not on PATH. Try --demo or --file PATH.")
    except subprocess.TimeoutExpired:
        raise ValueError("oc timed out. Check your connection and login.")
    if res.returncode:
        raise ValueError(clean(res.stderr.decode('utf-8', 'replace')).strip()[:1200] or 'oc command failed')
    return res.stdout.decode('utf-8', 'replace').strip()


def scope(ctx, ns):
    return ['--context=' + ctx, '--namespace=' + validate(ns, 'namespace')]


def list_pods(ctx, ns):
    cols = ('custom-columns=NAME:.metadata.name,PHASE:.status.phase,'
            'CONTAINERS:.spec.containers[*].name,INIT:.spec.initContainers[*].name')
    raw = run_oc(['get', 'pods', '-o', cols, '--no-headers'] + scope(ctx, ns))
    pods = []
    for row in raw.splitlines():
        parts = row.split()
        if len(parts) < 3 or not NAME.fullmatch(parts[0]):
            continue
        names = [v for field in parts[2:] for v in field.split(',') if NAME.fullmatch(v)]
        pods.append((parts[0], parts[1], names))
    if not pods:
        raise ValueError("No pods found in " + ns + ". Press p to choose a namespace.")
    return sorted(pods, key=lambda p: (p[1] != 'Running', p[0]))


def log_args(ctx, ns, pod, container, options, previous):
    args = ['oc', 'logs', validate(pod, 'pod')] + scope(ctx, ns)
    args.extend(['--timestamps=true', '--tail=' + str(options.tail)])
    if container:
        args += ['-c', validate(container, 'container')]
    if options.since:
        args.append('--since=' + options.since)
    if previous:
        args.append('--previous')
    elif not options.snapshot:
        args.append('--follow')
    return args


class Feed:
    """Bounded queue. When paused, backpressure reaches oc instead of growing RAM."""
    def __init__(self):
        self.events = queue.Queue(512)
        self.ended = threading.Event()
        self.proc = []
        self.active = set()
        self.errors = collections.deque(maxlen=12)

    def offer(self, src, kind, data):
        while not self.ended.is_set():
            try:
                self.events.put((src, kind, data), timeout=.15)
                return
            except queue.Full:
                pass

    def start(self, src, cmd):
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             stdout=subprocess.PIPE, bufsize=65536)
        self.proc.append(p)
        self.active.add(src)

        def drain_errors():
            with p.stderr:
                for line in iter(lambda: p.stderr.readline(4096), b''):
                    self.offer(src, "note", clean(line.decode('utf-8', 'replace')).strip())

        def read():
            with p.stdout:
                while not self.ended.is_set():
                    raw = p.stdout.readline(MAX_EVENT)
                    if not raw:
                        break
                    self.offer(src, "line", raw.decode('utf-8', 'replace'))
            code = p.wait()
            errors.join(1)
            self.offer(src, "exit", code)
        errors = threading.Thread(target=drain_errors, daemon=True)
        errors.start()
        threading.Thread(target=read, daemon=True).start()

    def pump(self, history):
        changed = False
        until = time.monotonic() + .055
        while time.monotonic() < until:
            try:
                src, kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            changed = True
            if kind == 'line':
                if len(value) >= MAX_EVENT and not value.endswith('\n'):
                    history.splits += 1
                history.push(src, value)
            elif kind == 'note':
                self.errors.append(src + ' | ' + value)
            else:
                self.active.discard(src)
                if value and not any(err.startswith(src + ' | ') for err in self.errors):
                    self.errors.append('%s | oc stopped (exit %s)' % (src, value))
        return changed

    def close(self):
        self.ended.set()
        for p in self.proc:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        for p in self.proc:
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


# Each screen row is a list of (text, style). Render only changed rows on a VDI.
# Palette entries are Windows console foreground, background.
INK = {
    'text': (7, 0), 'muted': (8, 0), 'accent': (11, 0), 'white': (15, 0),
    'tag': (0, 11), 'bar': (15, 1), 'focus': (15, 1), 'pill': (0, 14),
    'WARN': (14, 0), 'ERROR': (12, 0), 'FATAL': (15, 4), 'INFO': (10, 0),
    'DEBUG': (13, 0), 'TRACE': (9, 0), 'bad': (12, 0), 'dimbar': (11, 1),
    'hit': (0, 14), 'status': (0, 7), 'ok': (10, 0)
}
RGB = ['10151e', '203b58', '25814c', '17bcc6', '9f294c', '9d59bc', 'e08c46', 'c3ced9',
       '8295aa', '8baff5', '77dba3', '58dfd1', 'ff828d', 'c59ff8', 'ffcc75', 'eef5fc']
MAP = [0, 4, 2, 6, 1, 5, 3, 7]


def sgr(n, bg):
    if os.environ.get('COLORTERM') in ('truecolor', '24bit') or os.environ.get('WT_SESSION'):
        r = RGB[n]
        return ('48' if bg else '38') + ';2;' + ';'.join(str(int(r[i:i+2], 16)) for i in (0, 2, 4))
    return str((40 if bg else 30) + (60 if n >= 8 else 0) + MAP[n % 8])


CODES = {k: '\033[' + sgr(f, False) + ';' + sgr(b, True) + 'm' for k, (f, b) in INK.items()}


def width(c):
    if ord(c) < 128:
        return 1
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in 'WF' else 1


def clip(s, n, pad=False):
    if n <= 0:
        return ''
    if hasattr(s, 'isascii') and s.isascii():
        return s[:n].ljust(n) if pad else s[:n]
    used = 0
    for i, c in enumerate(s):
        size = width(c)
        if used + size > n:
            s = s[:i]
            break
        used += size
    return s + (' ' * (n - used) if pad else '')


def fit(row, n):
    result = []
    for value, key in row:
        if not n:
            break
        text = clip(clean(str(value)).replace('\n', ' '), n)
        if text:
            result.append((text, key if key in INK else 'text'))
            n -= sum(map(width, text))
    if n:
        key = row[-1][1] if row else 'text'
        result.append((' ' * n, key if key in ('bar', 'focus', 'dimbar', 'status') else 'text'))
    return result


def wrap(text, n):
    for line in text.split('\n'):
        if not line:
            yield ''
        start = 0
        while start < len(line):
            part = clip(line[start:start+n], n)
            yield part
            start += len(part)


def one(text, style='text'):
    return [(text, style)]


def highlight(text, terms, style='text'):
    terms = [re.escape(t) for t in terms if t][:18]
    if not terms:
        return one(text, style)
    parts = re.split('(' + '|'.join(terms) + ')', text, flags=re.I)
    return [(val, 'hit' if idx % 2 else style) for idx, val in enumerate(parts) if val]


class Terminal:
    def __enter__(self):
        self.old = []
        self.legacy = False
        self.pending = b''
        if WINDOWS:
            import ctypes as ct
            from ctypes import wintypes as wt
            import msvcrt
            self.handle = wt.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
            self.win = ct.windll.kernel32
            mode = wt.DWORD()
            if not self.win.GetConsoleMode(self.handle, ct.byref(mode)):
                raise ValueError('Use a PowerShell console or winpty python under Git Bash.')
            self.mode = mode.value
            if not self.win.SetConsoleMode(self.handle, self.mode | 4):
                self.legacy = True
                self.info = (ct.c_short * 11)()
                if not self.win.GetConsoleScreenBufferInfo(self.handle, ct.byref(self.info)):
                    raise ValueError("Cannot read Windows console. Use --print.")
                self.attr = self.info[4]
        else:
            import tty
            import termios
            self.saved = termios.tcgetattr(0)
            tty.setcbreak(0)
        if not self.legacy:
            sys.stdout.write('\033[?1049h\033[?25l\033[2J')
            sys.stdout.flush()
        return self

    def __exit__(self, *_):
        try:
            if not self.legacy:
                sys.stdout.write('\033[0m\033[?25h\033[?1049l')
                sys.stdout.flush()
            else:
                self.win.SetConsoleTextAttribute(self.handle, self.attr)
                self.old = []
                self.draw([])
                self.win.SetConsoleTextAttribute(self.handle, self.attr)
                self.win.SetConsoleCursorPosition(self.handle, self.info[5] | (self.info[6] << 16))
        finally:
            if WINDOWS:
                self.win.SetConsoleMode(self.handle, self.mode)
            else:
                import termios
                termios.tcsetattr(0, termios.TCSADRAIN, self.saved)

    def size(self):
        if self.legacy:
            import ctypes as ct
            self.win.GetConsoleScreenBufferInfo(self.handle, ct.byref(self.info))
            return max(1, self.info[7]-self.info[5]), max(1, self.info[8]-self.info[6]+1)
        w, h = shutil.get_terminal_size((100, 30))
        return max(1, w - 1), max(1, h)

    def draw(self, lines):
        w, h = self.size()
        frame = [fit(lines[i] if i < len(lines) else [], w) for i in range(h)]
        chunks = []
        for y, row in enumerate(frame):
            if y < len(self.old) and row == self.old[y]:
                continue
            if self.legacy:
                import ctypes as ct
                pos = self.info[5] | ((self.info[6]+y) << 16)
                self.win.SetConsoleCursorPosition(self.handle, pos)
                for value, style in row:
                    fg, bg = INK[style]
                    self.win.SetConsoleTextAttribute(self.handle, fg | (bg << 4))
                    cnt = ct.c_ulong()
                    self.win.WriteConsoleW(self.handle, ct.c_wchar_p(value), len(value.encode('utf-16-le')) // 2, ct.byref(cnt), None)
            else:
                chunks.append('\033[%d;1H' % (y+1) + ''.join(CODES[key]+value for value, key in row))
        self.old = frame
        if chunks:
            sys.stdout.write(''.join(chunks))
            sys.stdout.flush()

    def key(self, wait=.08):
        if WINDOWS:
            import msvcrt
            until = time.monotonic()+wait
            while not msvcrt.kbhit():
                if time.monotonic() >= until:
                    return ''
                time.sleep(.01)
            c = msvcrt.getwch()
            if c in ('\x00', '\xe0'):
                return {'H':'up','P':'down','K':'left','M':'right','G':'home','O':'end',
                        'I':'pgup','Q':'pgdn','S':'del'}.get(msvcrt.getwch(), '')
        else:
            if not self.pending:
                if not select.select([0], [], [], wait)[0]:
                    return ''
                self.pending = os.read(0, 8192)
                if not self.pending:
                    raise KeyboardInterrupt
            if self.pending.startswith(b'\033'):
                if len(self.pending) < 3 and select.select([0], [], [], .025)[0]:
                    self.pending += os.read(0, 8192)
                m = re.match(b'\x1b(?:\\[|O)[0-9;]*[A-Za-z~]', self.pending)
                if m:
                    self.pending = self.pending[len(m[0]):]
                    return {b'A':'up', b'B':'down', b'C':'right', b'D':'left', b'5~':'pgup', b'6~':'pgdn',
                            b'H':'home',b'F':'end', b'1~':'home', b'4~':'end', b'3~':'del'}.get(m[0][2:], '')
            b = self.pending[0]
            n = 1 if b < 192 else 2 if b < 224 else 3 if b < 240 else 4
            while len(self.pending) < n and select.select([0], [], [], .03)[0]:
                chunk = os.read(0, 8192)
                if not chunk:
                    break
                self.pending += chunk
            c = self.pending[:n].decode('utf-8', 'replace')
            self.pending = self.pending[n:]
        if c == '\x03':
            raise KeyboardInterrupt
        return {'\r':'enter','\n':'enter','\b':'back','\x7f':'back','\x1b':'esc',
                '\x15':'clear', '\t':'tab', '\x06':'find'}.get(c, c)


def clipboard(text):
    if WINDOWS:
        cmd = [os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'clip.exe')]
        data = text.replace('\n', '\r\n').encode('utf-16-le')
    else:
        cmd = next((v for v in (['pbcopy'], ['wl-copy'], ['xclip', '-selection', 'clipboard'],
                                ['xsel', '--clipboard', '--input'], ['clip.exe']) if shutil.which(v[0])), None)
        if not cmd:
            raise ValueError("No clipboard tool. Use --print, or select text in your terminal.")
        data = text.encode('utf-16-le' if cmd[0] == 'clip.exe' else 'utf-8')
    r = subprocess.run(cmd, input=data, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=4)
    if r.returncode:
        raise ValueError("Clipboard unavailable or blocked on this desktop.")


HELP = """LOGSCOPE    |    Keyboard guide

Search
  /  or Ctrl+F    Search all fields, messages and stack frames
  Ctrl+U          Clear the text you are editing
  Enter           Apply search / open selected event
  Esc             Undo a filter / return from details
  x               Clear every filter, keep the current row
  e               Toggle issues (WARN, ERROR, FATAL or exceptions)
  l               Cycle severity filters        [ ]  Previous / next issue
  d               Rank repeated issues in the current results
  t               Exact trace across loaded pods, including INFO
  i               Choose MDC value to filter (trace/span/auth/biz/app)
  a               Reveal surrounding events, Esc restores results

Query examples    |    Case insensitive, all terms must match
  "Cleaned List" -48612         Exact phrase, exclude a term
  logger:Reader line=85         Contains Reader, exact line 85
  trace:007b -level=DEBUG       Trace prefix or fragment, skip DEBUG
  app:directory biz=batch-12    Service plus exact business ID
  "Caused by" timeout           Both can match inside one stack
  Fields: app, traceId, spanId, authId, bizId, logger, line, pid,
  thread, level, pod, time, msg. Short names: trace, span, auth, biz.

Read and copy
  Up/Down j/k     Move selection or scroll details
  PgUp/PgDn g/G   Page, first or last          Space  Pause / resume
  Enter           Inspect parsed fields, root cause and full stack
  r               Raw / formatted detail       n/N    Next / previous hit
  Left/Right      Previous / next event in detail view
  b / B           Bookmark / toggle bookmarks
  y / T           Copy one full event / trace ID
  Y               Copy all filtered events after confirmation
  ? / q           Help / close or quit

OpenShift    |    Selecting a source starts a fresh buffer
  o               Find pods, Tab marks up to six, Enter opens
  c               Switch container on a single pod
  p               Type a namespace on the active context
  s / u           SIT / UAT shortcuts (ask once if unset)
  f               Reload logs from current source
  v               Previous container snapshot / current logs
  w               Set history window, e.g. 30m, 2h or blank
  !               Source details and oc diagnostics

Only selected streams are searched. Ordering is receipt order, except
that a trace view sorts by the timestamp supplied by oc. Copies include
timestamps, MDC and stack data. Confirm clipboard use is permitted."""


def location(event):
    name = event.logger.split('.')[-1]
    return name + (':' + event.fields['line'] if event.fields.get('line') else '')


def details(e, w, raw, terms):
    lines = []
    def add(s, style='text', indent='  '):
        for chunk in wrap(s, max(w-len(indent)-1, 12)):
            lines.append(one(indent) + highlight(chunk, terms, style))
    if raw:
        add(e.raw, 'white')
        return lines
    for label, value in [('source', e.src), ('timestamp', e.stamp), ('logger', e.logger + (
            ':' + e.fields['line'] if e.fields.get('line') else ''))] + [
            (key, e.fields.get(key, '')) for key in ('thread','pid') + MDC + ('requestId',)]:
        if value:
            for i, part in enumerate(wrap(value, max(16, w - 16))):
                lines.append(one('  %-12s' % (label if i == 0 else ''), 'muted') +
                             highlight(part, terms, 'accent' if label in MDC[1:] else 'white'))
    lines.append([])
    if e.cause:
        add('ROOT CAUSE', 'ERROR')
        add(e.cause, 'white')
        lines.append([])
    add('MESSAGE', 'accent')
    add(e.msg, 'white')
    if e.stack:
        lines.append([])
        add('STACK TRACE', 'accent')
        for line in e.stack.split('\n'):
            add(line, 'WARN' if line.strip().startswith('Caused by:') else 'text')
    body = e.body if e.is_json else e.msg
    start = body.find('{')
    if start >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(body[start:])
            pieces = []
            size = 0
            for piece in json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False).iterencode(obj):
                size += len(piece)
                if size > MAX_EVENT*2:
                    pieces.append('\n[pretty view clipped, press r for raw text]')
                    break
                pieces.append(piece)
            pretty = clean(''.join(pieces))
        except (ValueError, RecursionError, OverflowError):
            pass
        else:
            lines.append([])
            add('JSON', 'accent')
            add(pretty)
    return lines


def oc_target(opts):
    ctx = opts.context or run_oc(['config', 'current-context'])
    if not ctx:
        raise ValueError("No active oc context. Log in first.")
    return ctx


def profile(key, ctx):
    ns, named = PROFILES[key]
    return (os.environ.get('LOGSCOPE_' + key) or ns,
            os.environ.get('LOGSCOPE_' + key + '_CONTEXT') or named or ctx)


def load_history(opts):
    h = History(opts.limit)
    for path in (['demo'] if opts.demo else opts.file):
        rows = demo() if opts.demo else read_file(path, opts.encoding)
        for line in rows:
            if len(line) >= MAX_EVENT and not line.endswith('\n'):
                h.splits += 1
            h.push(path, line)
    return h


class App:
    def __init__(self, term, opts):
        self.term, self.opts = term, opts
        self.local = bool(opts.demo or opts.file)
        self.filters = Filter(opts.search, 'ISSUES' if opts.issues else 'ALL')
        self.back = []
        self.hist = History(opts.limit)
        self.feed = Feed()
        self.ns = self.ctx = self.env = ''
        self.targets = []
        self.previous = opts.previous
        self.paused = False
        self.follow = not self.local
        self.selected, self.top = 0, 0
        self.items, self.nums = [], []
        self.notice, self.expiry = '', 0
        self.presets = {}
        self.index = 0
        self.changed = True

    def note(self, msg):
        self.notice, self.expiry = str(msg), time.monotonic()+4

    def title(self, right='', label=''):
        if not label:
            label = ('DEMO' if self.opts.demo else 'FILE') if self.local else (
                (self.env+' / ' if self.env else '') + (self.ns or 'OpenShift'))
        return [(' LOGSCOPE ', 'tag'), ('  '+label+'  ', 'bar'), (right, 'dimbar')]

    def pick(self, title, rows, multi=False, hint=''):
        # rows contain (label, return value)
        if not rows:
            self.note('No available choices')
            return None
        query = ''
        cursor = 0
        marked = []
        while True:
            w, h = self.term.size()
            filtered = [i for i, (label, _) in enumerate(rows) if query.casefold() in label.casefold()]
            cursor = max(0, min(cursor, len(filtered)-1))
            count = max(1, h-5)
            top = max(0, min(cursor-count//2, len(filtered)-count))
            status = ('   Tab mark %s/%s' % (len(marked), MAX_PODS)) if multi else ''
            frame = [self.title('', title), one('  '+hint, 'muted'),
                     [(' / ', 'accent'), (query+'_  ', 'white'), ('%d matches' % len(filtered), 'muted')], []]
            for j in range(top, min(top + count, len(filtered))):
                i = filtered[j]
                prefix = (' > ' if j == cursor else '   ') + (('[x] ' if i in marked else '[ ] ') if multi else '')
                frame.append(one(prefix+rows[i][0], 'focus' if j == cursor else 'ok' if i in marked else 'text'))
            frame += [[]] * (h-len(frame)-1)
            frame.append(one(' Type to filter   Arrows move'+status+'   Enter select   Esc cancel', 'bar'))
            self.term.draw(frame)
            k = self.term.key(.25)
            if k == 'esc':
                return None
            if k in ('up', 'down', 'pgup', 'pgdn', 'home', 'end'):
                cursor += {'up':-1,'down':1,'pgup':-count,'pgdn':count,'home':-len(rows),'end':len(rows)}[k]
            elif k == 'tab' and multi and filtered:
                i = filtered[cursor]
                if i in marked:
                    marked.remove(i)
                elif len(marked) < MAX_PODS:
                    marked.append(i)
                cursor += 1
            elif k == 'enter' and (filtered or marked):
                if multi:
                    return [rows[i][1] for i in marked or [filtered[cursor]]]
                return rows[filtered[cursor]][1]
            elif k in ('back', 'clear'):
                query, cursor = query[:-1] if k == 'back' else '', 0
            elif len(k) == 1 and k.isprintable():
                query, cursor = query+k, 0

    def prompt(self, title, value='', hint=''):
        pos = len(value)
        while True:
            w, h = self.term.size()
            start = max(0, pos - max(8, w//2-6))
            row = [(' > ', 'accent'), (value[start:pos], 'white'), (value[pos:pos+1] or ' ', 'tag'),
                   (value[pos+1:], 'white')]
            frame = [self.title('', title), [], row, [], one('  '+hint, 'muted'),
                     one('  Enter apply    Ctrl+U clear    Esc cancel', 'accent')]
            if title == 'Search':
                match_filter = Filter(value, self.filters.mode, self.filters.trace, self.filters.group)
                results = [e for e in self.hist.rows.values() if match_filter.accepts(e)]
                frame.extend([[], one('  %d matches   /   %s' % (len(results), self.filters.mode), 'white')])
                for e in results[-max(1, h-9):]:
                    frame.append(self.row(e, w, False, match_filter))
            self.term.draw(frame)
            k = self.term.key(.35)
            if k == 'enter':
                return value.strip()
            if k == 'esc':
                return None
            if k == 'clear':
                pos, value = 0, ''
            elif k == 'back' and pos:
                value, pos = value[:pos-1]+value[pos:], pos-1
            elif k == 'del':
                value = value[:pos]+value[pos+1:]
            elif k in ('left','right','home','end'):
                pos = min(len(value), max(0, {'left':pos-1,'right':pos+1,'home':0,'end':len(value)}[k]))
            elif len(k) == 1 and k.isprintable() and len(value) < 512:
                value, pos = value[:pos]+k+value[pos:], pos+1

    def show(self, title, text):
        offset = 0
        while True:
            w, h = self.term.size()
            height = max(1, h-2)
            rows = list(wrap(text, max(16, w-4)))
            offset = min(max(0, offset), max(len(rows)-height, 0))
            frame = [self.title('', title)]
            for line in rows[offset:offset+height]:
                frame.append(one('  '+line, 'text' if line.startswith(' ') else 'accent'))
            frame += [[]] * (h-len(frame)-1)
            frame.append(one(' Up/Down scroll    PgUp/PgDn page    Esc or q close', 'bar'))
            self.term.draw(frame)
            k = self.term.key(.4)
            if k in ('q', '?', 'esc', 'enter'):
                return
            offset += {'up':-1, 'down':1,'j':1,'k':-1,'pgup':-height,'pgdn':height,'g':-len(rows),'G':len(rows)}.get(k, 0)

    def connect(self, ctx, ns, targets, env, prev=False):
        new_feed = Feed()
        try:
            for pod, container in targets:
                new_feed.start(pod + ('/'+container if container else ''),
                               log_args(ctx, ns, pod, container, self.opts, prev))
        except BaseException:
            new_feed.close()
            raise
        self.feed.close()
        self.feed, self.ctx, self.ns, self.env = new_feed, ctx, ns, env
        self.targets, self.previous = targets, prev
        self.hist = History(self.opts.limit)
        self.selected = self.top = 0
        self.follow, self.paused = True, False
        self.changed = True
        self.back = []
        self.filters = Filter(self.opts.search, 'ISSUES' if self.opts.issues else 'ALL')
        self.notice = ''

    def choose_pods(self, ctx, ns, env='', cur=False):
        self.term.draw([self.title('', ns), one('  Reading pods from '+ctx, 'accent')])
        pods = list_pods(ctx, ns)
        if cur:
            chosen = [r for r in pods if r[0] == self.targets[0][0]]
            if not chosen:
                raise ValueError("Pod disappeared. Press o to refresh the list.")
        else:
            width_name = min(max(len(p[0]) for p in pods), max(32, self.term.size()[0]-35))
            rows = [('%-*s   %-12s %s' % (width_name, name, phase, ', '.join(names)), (name, names))
                    for name, phase, names in pods]
            chosen = self.pick((env+'  ' if env else '') + ns + '    /    Pods', rows, True,
                               'Context '+ctx+'   |   Marked pods take precedence')
            if not chosen:
                return
            chosen = [(pod, '', names) for pod, names in chosen]
        targets = []
        for pod, _, names in chosen:
            if len(names) > 1:
                container = self.pick('Container', [(n, n) for n in names], hint=pod)
                if container is None:
                    return
            else:
                container = names[0] if names else ''
            targets.append((pod, container))
        self.connect(ctx, ns, targets, env, self.previous)

    def switch_env(self, name):
        ns, ctx = self.presets[name]
        if not ns:
            ns = self.prompt(name+' namespace', '', 'Context '+ctx+'   |   Used only in this session')
            if not ns:
                return
            validate(ns, 'namespace')
        self.choose_pods(ctx, ns, name)
        if self.env == name:
            self.presets[name] = ns, ctx


    def select_filter(self, new, reset=False):
        if reset:
            self.back = []
        else:
            self.back = (self.back + [(self.filters, self.selected, self.follow)])[-25:]
        self.filters = new
        self.follow = False
        self.changed = True

    def update(self):
        if not self.changed:
            return
        rows = self.hist.rows.values()
        self.items = [e for e in rows if self.filters.accepts(e)]
        if self.filters.trace and not self.local:
            self.items.sort(key=lambda e: (e.order, e.num))
        self.nums = [e.num for e in self.items]
        if self.items:
            if self.follow:
                self.index = len(self.items)-1
            elif self.selected in self.nums:
                self.index = self.nums.index(self.selected)
            elif self.filters.trace:
                self.index = 0
            else:
                self.index = min(len(self.items)-1, bisect.bisect_left(self.nums, self.selected))
            self.selected = self.nums[self.index]
        else:
            self.index = 0
        self.counts = collections.Counter(e.level for e in self.items)
        self.issues = sum(1 for e in self.items if e.issue)
        self.changed = False

    def move(self, pos):
        if self.items:
            self.index = max(0, min(pos, len(self.items)-1))
            self.selected = self.items[self.index].num
            self.follow = False

    def row(self, e, w, active, filt):
        base = 'focus' if active else 'text'
        second = 'dimbar' if active else 'muted'
        marker = '*' if e.mark else '!' if e.issue and e.level not in ('WARN','ERROR','FATAL') else ' '
        cells = [('>' if active else ' ', 'tag' if active else 'text'), (marker, 'WARN' if marker != ' ' else base),
                 (' '+(e.time or '--:--:--').ljust(12)+' ', second),
                 (' %-5s ' % e.level[:5], e.level if e.level in INK else base)]
        if w >= 116:
            app = e.fields.get('app') or e.src.split('/')[0]
            cells.append((' '+clip(app, 16, True), second))
        if w >= 92:
            cells.append((' '+clip(location(e)[-22:], 22, True), 'dimbar' if active else 'accent'))
        if w >= 142:
            cells.append((' '+(e.trace[:8] or '-').ljust(8), second))
        if e.lines > 1 or e.stack:
            flag = '+%-3s' % (e.lines-1 if e.lines > 1 else 'S')
        else:
            flag = '    '
        cells.append((' '+flag+' ', second))
        summary = e.msg.split('\n', 1)[0]
        if filt.yes:
            found = next((tok for tok in filt.yes if tok in summary.casefold()), None)
            if not found:
                for s in (e.cause+'\n'+e.stack+'\n'+e.raw).splitlines():
                    if any(tok in s.casefold() for tok in filt.yes):
                        summary = s.strip()
                        found = next(tok for tok in filt.yes if tok in summary.casefold())
                        break
            if found:
                offset = summary.casefold().find(found)
                if offset > max(12, w-sum(len(v) for v, _ in cells)-len(found)):
                    summary = '... '+summary[max(0, offset-10):]
        cells.extend(highlight(summary[:w*2], filt.yes, base))
        cells.append(('', base))
        return cells

    def source_text(self):
        if self.opts.demo:
            return 'Synthetic Spring Boot / MDC   |   Try e, then d or Enter'
        if self.local:
            return ', '.join(self.opts.file)
        if not self.targets:
            return 'Choose a source with o, p, s or u'
        label = ', '.join(p+('/'+c if c else '') for p, c in self.targets)
        return ('%s   |   %s lines%s   |   %s' %
                (self.ctx, self.opts.tail, ' / '+self.opts.since if self.opts.since else '', label))

    def screen(self):
        w, h = self.term.size()
        if w < 52 or h < 12:
            self.term.draw([one('Enlarge to 54 x 12 or larger. q exits.', 'WARN')])
            return
        live = bool(self.feed.active)
        state = ('PAUSED' if self.paused else 'PREVIOUS' if self.previous else
                 ('LIVE' if not self.opts.snapshot else 'READING') if live else
                 'OFFLINE' if self.local else 'SNAPSHOT' if self.opts.snapshot else 'STOPPED')
        if live and len(self.targets)>1:
            state += ' %d/%d' % (len(self.feed.active), len(self.targets))
        mode = 'TAIL' if self.follow and not self.paused and live else 'READ'
        footer = self.notice if self.notice and time.monotonic()<self.expiry else ''
        if not footer and self.feed.errors:
            footer = '! Diagnostics   '+self.feed.errors[-1]
        header = self.title('  %s   %s   |   %d / %d events' % (state, mode, len(self.items), len(self.hist.rows)))
        header += [('  ! %d  ' % self.issues, 'WARN'), ('ERR %d  ' % (self.counts['ERROR']+self.counts['FATAL']), 'ERROR'),
                   ('WARN %d' % self.counts['WARN'], 'WARN'), ('', 'bar')]
        frame = [header, one('  '+self.source_text(), 'muted')]
        frame.append([(' / ', 'tag'), ('  '+self.filters.label()+'  ', 'white'),
                      ('Esc back' if self.back else '   / search', 'muted')])
        label = '   TIME          LEVEL  '
        if w >= 116:
            label += 'APP / SOURCE     '
        if w >= 92:
            label += 'LOGGER : LINE          '
        if w >= 142:
            label += 'TRACE    '
        frame.append(one(label+'STACK MESSAGE', 'bar'))
        height = h-9
        self.top = max(0, min(self.top, len(self.items)-height))
        if not self.top <= self.index < self.top+height:
            self.top = max(0, min(self.index-height//2, len(self.items)-height))
        for j in range(self.top, min(len(self.items), self.top+height)):
            frame.append(self.row(self.items[j], w, j == self.index, self.filters))
        if not self.items:
            msg = ('No matches. Press x to clear filters.' if self.hist.rows else 'Waiting for log lines...' if live
                   else 'No events. Press ! for source details.' if self.local else 'No events. Press ! for details, o for pods.')
            frame.append(one('  '+msg, 'WARN'))
        frame += [[]] * max(0, h-5-len(frame))
        if self.items:
            e = self.items[self.index]
            info = e.fields
            frame.append([(' #%d/%d ' % (self.index+1, len(self.items)), 'tag'),
                          (' '+location(e)+'  ', 'white'), ('trace ', 'muted'), (e.trace or '-', 'accent'),
                          ('   biz ', 'muted'), (info.get('bizId') or '-', 'text'),
                          ('   auth ', 'muted'), (info.get('authId') or '-', 'text')])
            frame.append(one('  '+(e.cause or e.msg.split('\n',1)[0]), 'WARN' if e.cause else 'white'))
        else:
            frame.extend([[], []])
        prefix = ('%d expired  ' % self.hist.evicted if self.hist.evicted else '') + (
                  '%d split  ' % self.hist.splits if self.hist.splits else '')
        shortcuts = 's SIT   u UAT   p namespace   o pods   c container   v previous   f reload' if not self.local else (
            'a context   [ ] issues   b bookmark   Y copy results   x clear')
        frame.append(one('  '+prefix+(footer or shortcuts), 'WARN' if footer or prefix else 'muted'))
        if w < 94:
            frame.append(one(' / find  e issues  t trace  Enter view  y copy  ? help  q quit  d group  i MDC', 'bar'))
            frame.append(one(' Esc back  x reset  ! source  Space pause/resume  g/G first/last  arrows move', 'status'))
        else:
            frame.append(one(' / search   e issues   d group   t trace   i MDC   Enter inspect   y copy   ? help   q quit', 'bar'))
            frame.append(one(' Space pause/resume   g/G first/last   Esc back   x reset   ! source   arrows move', 'status'))
        self.term.draw(frame)

    def copy(self, k, event):
        if k == 'T':
            if not event.trace:
                self.note('No trace ID in this event')
                return
            clipboard(event.trace)
            self.note('Trace ID copied')
        elif k == 'Y':
            prompt = self.prompt('Copy %d events?' % len(self.items), '', 'Type yes to copy all matching logs, including MDC and stack data.')
            if prompt != 'yes':
                return
            multi = len(set(e.src for e in self.items)) > 1
            clipboard('\n'.join(('['+e.src+'] ' if multi else '')+e.raw for e in self.items))
            self.note('Copied %d events' % len(self.items))
        else:
            clipboard(event.raw)
            self.note('Copied event with %d log line(s)' % event.lines)

    def inspect(self, raw=False):
        self.follow = False
        offset, cache = 0, None
        while True:
            e = self.items[self.index]
            w, h = self.term.size()
            height = max(1, h-3)
            if cache != (e.num, w, raw):
                cache = (e.num, w, raw)
                rows = details(e, w, raw, self.filters.yes)
                hits = [i for i, r in enumerate(rows) if any(style == 'hit' for _, style in r)]
                offset = 0
            offset = max(0, min(offset, len(rows)-height))
            frame = [self.title('   %s / %s   %s   %d-%d of %d' % (
                self.index+1, len(self.items), 'RAW' if raw else 'DETAIL', offset+1, min(offset+height,len(rows)), len(rows)))]
            frame.append([(' '+e.level+' ', e.level), ('  '+(e.cause or e.msg).split('\n')[0], 'white')])
            frame += rows[offset:offset+height]
            frame += [[]]*(h-len(frame)-1)
            foot = self.notice if self.notice and time.monotonic()<self.expiry else ''
            frame.append(one(' '+(foot or 'Esc back   r raw/pretty   n/N hit   Left/Right event   y copy   T copy ID   t trace   i MDC'), 'bar'))
            self.term.draw(frame)
            k = self.term.key(.3)
            if k in ('esc','q','enter'):
                return
            if k in ('right','left'):
                self.move(self.index + (1 if k == 'right' else -1))
            elif k == 'r':
                raw = not raw
            elif k in ('t','i','a','/'):
                self.handle(k)
                return
            elif k in ('y', 'T'):
                self.copy(k, e)
            elif k == 'b':
                e.mark = not e.mark
                self.note('Bookmarked' if e.mark else 'Bookmark removed')
                self.changed = True
            elif k in ('n','N'):
                if not hits:
                    self.note('No highlighted lines here. Try r for raw text.')
                elif k == 'n':
                    offset = next((i for i in hits if i>offset), hits[0])
                else:
                    offset = next((i for i in reversed(hits) if i<offset), hits[-1])
            else:
                offset += {'up':-1, 'down':1,'j':1,'k':-1,'pgup':-height,'pgdn':height,'g':-len(rows),'G':len(rows)}.get(k,0)


    def handle(self, k):
        e = self.items[self.index] if self.items else None
        f = self.filters
        if k == '?':
            self.show('Help', HELP)
        elif k in ('/', 'find'):
            ans = self.prompt('Search', f.query, 'logger:Reader line=85   "Read timed out"   -DEBUG   trace:abc   biz=123')
            if ans is not None:
                self.select_filter(Filter(ans, f.mode, f.trace, f.group))
        elif k == 'esc' and self.back:
            self.filters, self.selected, self.follow = self.back.pop()
            self.changed = True
        elif k == 'x' or k == 'esc':
            self.select_filter(Filter(), reset=True)
        elif k == 'a':
            self.select_filter(Filter())
            self.top = max(0, self.index - self.term.size()[1]//2)
        elif k in ('e', 'l', 'B'):
            mode = {'e':'ISSUES','B':'BOOKMARKS','l':MODES[(MODES.index(f.mode)+1)%len(MODES)]}[k]
            self.select_filter(Filter(f.query, 'ALL' if mode == f.mode else mode, f.trace, f.group))
        elif k == 'd':
            counts = collections.Counter(evt.reason() for evt in self.items if evt.issue)
            rows = [(' %5d    %s' % (count, name), name) for name, count in counts.most_common()]
            group = self.pick('Issue groups', rows, hint='COUNT    LAST CAUSE / NORMALIZED MESSAGE')
            if group is not None:
                self.select_filter(Filter(f.query, f.mode if f.mode != 'ALL' else 'ISSUES', f.trace, group))
        elif k == 't' and e:
            if e.trace:
                self.select_filter(Filter(trace=e.trace))
            else:
                self.note('No trace ID on this event. Try i for other fields.')
        elif k == 'i' and e:
            fields = [(key, e.fields.get(key)) for key in MDC[1:]+('app','thread','logger','pod')]
            value = self.pick('Filter by value', [('%-10s  %s' % (key, val), (key, val)) for key, val in fields if val],
                              hint='Use the entire buffer for this value')
            if value:
                key, val = value
                new = Filter()
                new.tests.append((key, '=', val.casefold(), False))
                new.query = key + '=' + val
                self.select_filter(new)
        elif k in ('y','Y','T') and e:
            self.copy(k, e)
        elif k == 'b' and e:
            e.mark = not e.mark
            self.changed = True
        elif k in ('enter','right','r') and e:
            self.inspect(raw=k == 'r')
        elif k in ('[',']'):
            inc = 1 if k == ']' else -1
            for i in range(self.index+inc, len(self.items) if inc>0 else -1, inc):
                if self.items[i].issue:
                    self.move(i)
                    break
            else:
                self.note('No further issues in this direction')
        elif k in ('up','down','pgup','pgdn','home','end','g','G','j','k'):
            height = max(1, self.term.size()[1]-9)
            self.move(self.index+{'up':-1, 'down':1,'j':1,'k':-1,'pgup':-height,'pgdn':height,
                                  'home':-len(self.items),'end':len(self.items),'g':-len(self.items),'G':len(self.items)}[k])
            if k in ('G','end'):
                self.follow = True
        elif k == ' ':
            if self.feed.active:
                self.paused = not self.paused
                self.follow = not self.paused
                self.changed = True
            else:
                self.note('No stream in progress.')
        elif k == '!':
            info = self.source_text()
            for src in self.targets:
                info += '\n  '+ '/'.join(src)
            info += '\n\n%d events retained, %d expired, %d split\n' % (
                len(self.hist.rows), self.hist.evicted, self.hist.splits)
            info += '\n'.join(self.feed.errors)
            self.show('Source / diagnostics', info)
        elif self.local:
            if k in ('o','p','u','s','w','c','v','f'):
                self.note('Offline mode. Start without --demo or --file for oc.')
        elif k == 'o':
            self.choose_pods(self.ctx, self.ns, self.env)
        elif k == 'c' and len(self.targets) == 1:
            self.choose_pods(self.ctx, self.ns, self.env, cur=True)
        elif k == 'c':
            self.note('Use o to select pods and containers.')
        elif k == 'p':
            ns = self.prompt('Namespace', self.ns, 'Context '+self.ctx)
            if ns:
                self.choose_pods(self.ctx, ns)
        elif k in ('s', 'u'):
            self.switch_env('SIT' if k=='s' else 'UAT')
        elif k in ('v','f','w') and self.targets:
            if k == 'w':
                window = self.prompt('Time window', self.opts.since, '10m / 1h / 30s, or empty. Tail limit still applies.')
                if window is None:
                    return
                self.opts.since = duration(window)
            self.connect(self.ctx, self.ns, self.targets, self.env, not self.previous if k=='v' else self.previous)

    def start(self):
        opts = self.opts
        if self.local:
            self.hist = load_history(opts)
            if opts.demo:
                self.selected = 13
            return
        self.term.draw([self.title(), one('  Checking oc context...', 'accent')])
        self.ctx = oc_target(opts)
        self.presets = {key:profile(key, self.ctx) for key in PROFILES}
        if opts.env:
            self.env = opts.env
            self.ns, self.ctx = self.presets[self.env]
            if not self.ns:
                self.ns = self.prompt(self.env+' namespace', '', 'Context '+self.ctx)
                if not self.ns:
                    return False
                self.presets[self.env] = (self.ns, self.ctx)
        elif opts.namespace:
            self.ns = opts.namespace
        else:
            self.ns = run_oc(['config','view','--minify','--context='+self.ctx,
                              '-o=jsonpath={.contexts[0].context.namespace}']) or 'default'
        validate(self.ns, 'namespace')
        if opts.pod:
            self.connect(self.ctx, self.ns, [(p, opts.container or '') for p in opts.pod], self.env, self.previous)
        else:
            try:
                self.choose_pods(self.ctx, self.ns, self.env)
            except (ValueError, OSError) as err:
                self.feed.errors.append(str(err))

    def run(self):
        try:
            if self.start() is False:
                return
            dirty = True
            last_size = None
            while True:
                if not self.paused and self.feed.pump(self.hist):
                    self.changed = True
                if self.notice and time.monotonic() >= self.expiry:
                    self.notice = ''
                    dirty = True
                size = self.term.size()
                if dirty or self.changed or size != last_size:
                    self.update()
                    self.screen()
                    last_size = size
                    dirty = False
                k = self.term.key()
                if k == 'q':
                    return
                if k:
                    self.notice = ''
                    dirty = True
                    try:
                        self.handle(k)
                    except (ValueError, OSError, subprocess.SubprocessError) as err:
                        self.note(str(err))
                        self.feed.errors.append(str(err))
        finally:
            self.feed.close()


def duration(s):
    if s and not re.fullmatch(r'[1-9][0-9]*[smh]', s):
        raise ValueError('Expected a duration like 30s, 15m or 2h.')
    return s


def options(argv):
    p = argparse.ArgumentParser(description=__doc__)
    src = p.add_mutually_exclusive_group()
    src.add_argument('--demo', action='store_true', help='run offline with synthetic logs')
    src.add_argument('--file', '-F', action='append', help="read a local log snapshot (repeatable), '-' for stdin with --print")
    src.add_argument('--pod', action='append', help='read a specific pod (repeat up to 6 times) instead of opening the picker')
    p.add_argument('--container','-c', help='container for --pod')
    p.add_argument('--context', help='oc context, defaults to the current context')
    ns = p.add_mutually_exclusive_group()
    ns.add_argument('--env', choices=['SIT','UAT'], type=str.upper, help='use a namespace shortcut')
    ns.add_argument('-n','--namespace', help='OpenShift project name')
    p.add_argument('--tail', type=int, default=2000, help='lines per pod at startup (default 2000)')
    p.add_argument('--since', type=duration, default='', help='history window for oc, e.g. 30m')
    p.add_argument('--previous', action='store_true', help='previous container snapshot')
    p.add_argument('--snapshot', action='store_true', help='do not follow oc logs')
    p.add_argument('--limit', type=int, default=12000, help='retained events across all sources (default 12000)')
    p.add_argument('--search', '-S', default='', help='initial search')
    p.add_argument('--issues', action='store_true', help='start with warnings, errors and exceptions')
    p.add_argument('--encoding', default='auto', help='file decoding, default UTF-8 or UTF-16 with BOM')
    p.add_argument('--print', dest='batch', action='store_true', help='print matches from a file, stdin or demo, then exit')
    opts = p.parse_args(argv)
    if min(opts.tail, opts.limit) < 1:
        p.error('--tail and --limit must be positive')
    if opts.pod and (len(opts.pod)>MAX_PODS or len(opts.pod)!=len(set(opts.pod))):
        p.error('Choose up to six distinct pods.')
    if opts.container and not opts.pod:
        p.error('--container requires --pod')
    if opts.batch and not (opts.file or opts.demo):
        p.error('--print needs --file, --file - or --demo')
    if opts.file and '-' in opts.file and not opts.batch:
        p.error('Use --print with --file -')
    if opts.env and opts.context:
        p.error('Use a profile context with --env or specify --context with -n.')
    if (opts.demo or opts.file) and (opts.namespace or opts.context or opts.env or opts.previous or opts.since):
        p.error('Offline mode cannot use cluster source options.')
    return opts


def main(argv=None):
    opts = options(argv)
    if opts.batch:
        h = load_history(opts)
        filt = Filter(opts.search, 'ISSUES' if opts.issues else 'ALL')
        for e in h.rows.values():
            if filt.accepts(e):
                print(e.raw)
        if h.evicted or h.splits:
            print('Buffer: %d events expired, %d chunks split.' % (h.evicted, h.splits), file=sys.stderr)
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('Use an interactive terminal (PowerShell, Bash, or winpty python) or pass --print with --file.')
    with Terminal() as term:
        App(term, opts).run()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, LookupError, subprocess.SubprocessError) as exc:
        sys.exit('Logscope: '+clean(str(exc)))

