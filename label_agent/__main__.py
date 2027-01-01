"""The print agent: asks Redmine for print jobs every couple of seconds and prints them.

It prints labels on a Brother QL label printer, or pictures (e.g. key tickets) on a Star receipt printer.

Settings (environment):
  REDMINE_URL     Redmine's address, e.g. https://redmine.example.com (required)
  AGENT_TOKEN     the printer's token from Administration » Label printers (required)
  PRINTER_TYPE    brother_ql (default) or star
  PRINTER         the printer, e.g. tcp://192.168.0.100 (found on the network when not set)
  PRINTER_MODEL   default QL-820NWB (Brother) or TSP143IIILAN (Star)
  LABEL           brother_ql label size, default 62 (62mm continuous)
  CUT             Star: full (default), partial or none
  LOG_LEVEL       DEBUG, INFO (default) or WARNING
  VERIFY_SSL      0 to skip checking Redmine's certificate (default 1)
"""

import logging
import os
import signal
import sys
import time

import base64
import io

import requests
from PIL import Image

from . import __version__
from .finder import PrinterFinder, search_brother, search_star
from .label import HEIGHT, render
from .printer import Printer, PrinterError, PrinterUnreachable, parse_address
from .redmine import Redmine, Unauthorized
from .star import CUTS, StarPrinter

log = logging.getLogger('label_agent')

STATUS_EVERY = 60       # seconds between printer status checks (and reports to Redmine)
PAPER_OUT_STATUS_EVERY = 10   # ... while it's out of paper, to see the new roll go in soon after
MAX_BACKOFF = 60        # seconds, when Redmine can't be reached
REJECTED_WAIT = 60      # seconds after a rejected token, doubled each time (a server may ban an address that
MAX_REJECTED_WAIT = 900 # keeps being refused, and the whole shop shares one). Restarting the agent tries at once
# There while Redmine rejects the token, for whatever watches the container (print kits' heartbeat)
REJECTED_FILE = '/tmp/label-agent-token-rejected'


class Agent:
    def __init__(self, env):
        self.redmine = Redmine(env['REDMINE_URL'], env['AGENT_TOKEN'],
                               verify=env.get('VERIFY_SSL', '1') not in ('0', 'false', 'no'))
        self.star = (env.get('PRINTER_TYPE') or 'brother_ql').strip().lower() == 'star'
        self.model = env.get('PRINTER_MODEL') or ('TSP143IIILAN' if self.star else 'QL-820NWB')
        self.label = env.get('LABEL') or '62'
        self.cut = (env.get('CUT') or 'full').strip().lower()
        self.fixed_address = parse_address(env['PRINTER']) if env.get('PRINTER') else None
        if self.star and self.cut not in CUTS:
            raise ValueError(f'CUT must be one of {", ".join(CUTS)}')
        self.printer = None
        self.finder = None if self.fixed_address else PrinterFinder(
            search_star if self.star else search_brother, '' if self.star else self.model, self.printer_changed)
        self.printer_status = 'Not found on the network yet'
        # The roll: 'ok', 'low' (Star near-end sensor), 'out', or 'unknown' when the printer doesn't say
        self.paper = 'unknown'
        self.reported = None
        self.next_status_at = 0.0
        self.rejections = 0
        self.running = True

    # Printer

    def printer_changed(self):
        """The finder has another printer or address: check it, and tell Redmine, at the next poll"""
        self.next_status_at = 0.0

    def find_printer(self, force=False):
        """The printer: the one set in PRINTER, or the one found on the network (searched again when forced)"""
        if self.finder:
            if force:
                self.finder.look()
            entry = self.finder.current
            if not entry:
                self.printer = None
                self.printer_status = self.finder.problem()
                return None
            host, port = entry['host'], entry['port']
        else:
            host, port = self.fixed_address
        if not self.printer or (self.printer.host, self.printer.port) != (host, port):
            self.printer = (StarPrinter(host, port, self.cut) if self.star
                            else Printer(host, port, self.model, self.label))
        return self.printer

    def check_printer(self):
        printer = self.find_printer()
        if not printer:
            return
        try:
            self.printer_status = printer.check()
            self.paper = printer.paper
        except PrinterUnreachable as error:
            log.warning('%s', error)
            self.printer_status = 'Not reachable'
            if self.finder:
                self.finder.wake.set()  # it may have a new address
        log.debug('Printer %s: %s', printer.address, self.printer_status)

    def agent_info(self):
        """What Redmine shows about this agent, sent when it changes and every minute"""
        printer = self.printer
        entry = self.finder.current if self.finder else None
        return {
            'version': __version__,
            'printer_model': entry['name'] if entry and not self.star else self.model,
            'printer_address': printer.address if printer else '',
            'printer_status': self.finder.problem() if self.finder and not entry else self.printer_status,
            'paper': self.paper,
            **(self.finder.report() if self.finder else {'printer_fixed': True, 'printer': None, 'printers': []}),
        }

    # Print jobs

    def job_image(self, job):
        """What a job prints: a picture as it came, or a label drawn from its lines (label printers). A picture for
        a label printer is as wide as the roll (696 dots) and printed the way it's drawn, across the roll."""
        if job.get('image'):
            log.info('Printing picture %s (x%s)', job['id'], job.get('copies', 1))
            image = Image.open(io.BytesIO(base64.b64decode(job['image'])))
            if not self.star and image.width != HEIGHT:
                raise PrinterError(f'Pictures for a label printer are {HEIGHT} dots wide, not {image.width}')
            return image
        if self.star:
            raise PrinterError('Labels print on a label printer, and this is a receipt printer')
        lines = job.get('lines') or []
        log.info('Printing label %s: %s (x%s)', job['id'], ' / '.join(lines), job.get('copies', 1))
        return render(lines, job.get('min_length_mm', 25.4), job.get('max_length_mm', 101.6))

    def print_job(self, job):
        printer = None
        try:
            image = self.job_image(job)
            copies = max(1, min(int(job.get('copies') or 1), 10))
            printer = self.find_printer() or self.find_printer(force=True)
            if not printer:
                raise PrinterError(self.finder.problem())
            try:
                outcome = printer.print([image] * copies)
            except PrinterUnreachable:
                if not self.finder:
                    raise
                # Maybe it has a new address: search again and try once more
                printer = self.find_printer(force=True)
                if not printer:
                    raise
                outcome = printer.print([image] * copies)
            log.info('Job %s %s', job['id'], outcome)
            self.printer_status = 'Ready'
            self.paper = printer.paper
            paper_mm, pieces = printer.paper_used([image] * copies)
            self.send_result(job['id'], True, paper_mm=paper_mm, pieces=pieces)
        except Exception as error:
            log.error('Job %s failed: %s', job['id'], error)
            if printer is not None and printer.paper == 'out':
                # The roll ran out: say so on the next poll, and watch for the new one
                self.paper = 'out'
                self.printer_status = f'Error: {error}'
                self.next_status_at = time.monotonic() + PAPER_OUT_STATUS_EVERY
            self.send_result(job['id'], False, error)

    def send_result(self, job_id, printed, error=None, paper_mm=None, pieces=None):
        for attempt in range(5):
            try:
                self.redmine.report(job_id, printed, error, paper_mm=paper_mm, pieces=pieces)
                return
            except Unauthorized:
                raise
            except Exception as report_error:
                log.warning('Telling Redmine about label %s failed (%s), retrying', job_id, report_error)
                time.sleep(2 * (attempt + 1))
        log.error('Gave up telling Redmine about label %s', job_id)

    # A rejected token

    def token_rejected(self):
        """Counts a rejection and returns how long to wait before trying again: 1, 2, 4, 8, then 15 minutes"""
        self.rejections += 1
        try:
            open(REJECTED_FILE, 'w').close()
        except OSError as error:
            log.debug("Can't write %s: %s", REJECTED_FILE, error)
        return min(MAX_REJECTED_WAIT, REJECTED_WAIT * 2 ** min(self.rejections - 1, 10))

    def token_accepted(self):
        self.rejections = 0
        try:
            os.remove(REJECTED_FILE)
        except OSError:
            pass  # usually not there

    # Main loop

    def run(self):
        self.token_accepted()  # a restart starts over
        log.info('Print agent %s for %s (%s)', __version__, self.redmine.url, self.model)
        if self.finder:
            self.finder.start()
        wait = 2.0
        failures = 0
        while self.running:
            now = time.monotonic()
            if now >= self.next_status_at:
                self.check_printer()
                self.next_status_at = now + (PAPER_OUT_STATUS_EVERY if self.paper == 'out' else STATUS_EVERY)
                self.reported = None  # report every minute even without changes

            info = self.agent_info()
            if self.finder and self.finder.starting():
                # Said with every poll: Redmine keeps its jobs until the first searches are done
                info['searching'] = True
                self.reported = None
            try:
                answer = self.redmine.poll(info if info != self.reported else None)
                job, wait = answer['job'], answer['poll_seconds']
                if self.finder:
                    self.finder.redmine_says(answer)
                self.reported = info
                if self.rejections:
                    log.info('Redmine accepts the token again')
                    self.token_accepted()
                if failures:
                    log.info('Reaching Redmine again')
                failures = 0
                if job:
                    self.print_job(job)
                    continue  # there may be more waiting
                log.debug('No labels')
            except Unauthorized as error:
                wait = self.token_rejected()
                log.error('%s: check AGENT_TOKEN (Administration » Label printers). Trying again in %d minutes, '
                          'or restart the agent to try now', error, wait // 60)
            except requests.RequestException as error:
                failures += 1
                wait = min(MAX_BACKOFF, 2 ** min(failures, 6))
                (log.warning if failures in (1, 5) or failures % 30 == 0 else log.debug)(
                    "Can't reach Redmine (%s), trying again in %ss", error, wait)
            self.sleep(wait)

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        while self.running and time.monotonic() < end:
            time.sleep(min(0.5, end - time.monotonic()))

    def stop(self, *_):
        log.info('Stopping')
        self.running = False
        if self.finder:
            self.finder.stop()


def main():
    logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO').upper(),
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    # brother_ql logs every byte of status at DEBUG and expected conversion notes at INFO
    logging.getLogger('brother_ql').setLevel(logging.WARNING)
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    missing = [name for name in ('REDMINE_URL', 'AGENT_TOKEN') if not os.environ.get(name)]
    if missing:
        log.error('Set %s', ' and '.join(missing))
        return 2
    try:
        agent = Agent(os.environ)
    except ValueError as error:
        log.error('%s', error)
        return 2
    signal.signal(signal.SIGTERM, agent.stop)
    signal.signal(signal.SIGINT, agent.stop)
    agent.run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
