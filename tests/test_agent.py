import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from label_agent.__main__ import Agent


class FakeRedmine:
    """Redmine's label agent API: hands out the given jobs, records results"""

    def __init__(self, jobs, token='qbl_test'):
        self.jobs = list(jobs)
        self.results = {}
        self.polls = []
        self.says = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'] or 0)) or b'{}')
                if self.headers.get('Authorization') != f'Bearer {token}':
                    return self.reply(401, {'error': 'unauthorized'})
                if self.path == '/label_agent/poll':
                    outer.polls.append(body)
                    job = outer.jobs.pop(0) if outer.jobs else None
                    return self.reply(200, {'job': job, 'poll_seconds': 0.2, **outer.says})
                if self.path.startswith('/label_agent/jobs/'):
                    outer.results[int(self.path.split('/')[3])] = body
                    return self.reply(200, {'ok': True})
                self.reply(404, {})

            def reply(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def run_agent(agent, until, seconds=10):
    thread = threading.Thread(target=agent.run, daemon=True)
    thread.start()
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        time.sleep(0.05)
    agent.stop()
    thread.join(5)


def test_prints_jobs_and_reports_back(fake_printer):
    printer = fake_printer()
    redmine = FakeRedmine([
        {'id': 7, 'lines': ['SMITH', 'E1234'], 'copies': 1, 'max_length_mm': 101.6, 'min_length_mm': 25.4},
        {'id': 8, 'lines': [], 'copies': 1},
    ])
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test',
                   'PRINTER': f'tcp://127.0.0.1:{printer.port}'})
    run_agent(agent, lambda: len(redmine.results) == 2)
    redmine.close()

    # The paper it used: the label's length plus the roll's feed margins, one piece
    assert redmine.results[7]['status'] == 'printed'
    assert redmine.results[7]['pieces'] == 1
    assert 30 < redmine.results[7]['paper_mm'] < 110
    assert redmine.results[8]['status'] == 'failed'
    assert 'paper_mm' not in redmine.results[8]
    # The first poll tells Redmine about the printer and its roll
    assert redmine.polls[0]['agent']['printer_address'] == f'127.0.0.1:{printer.port}'
    assert redmine.polls[0]['agent']['printer_status'] == 'Ready, 62mm continuous'
    assert redmine.polls[0]['agent']['paper'] == 'ok'
    # ... and later polls don't repeat it
    assert 'agent' not in redmine.polls[-1]


def test_unreachable_printer_fails_the_job():
    redmine = FakeRedmine([{'id': 9, 'lines': ['SMITH', 'W42'], 'copies': 1}])
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test', 'PRINTER': 'tcp://127.0.0.1:1'})
    run_agent(agent, lambda: 9 in redmine.results)
    redmine.close()
    assert redmine.results[9]['status'] == 'failed'
    assert "Can't reach the printer" in redmine.results[9]['error']


def test_wrong_token_keeps_running_without_printing():
    redmine = FakeRedmine([{'id': 1, 'lines': ['X'], 'copies': 1}], token='qbl_other')
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test', 'PRINTER': 'tcp://127.0.0.1:1'})
    run_agent(agent, lambda: False, seconds=1)
    redmine.close()
    assert redmine.jobs and not redmine.results


def test_rejected_token_waits_longer_each_time(tmp_path, monkeypatch):
    import label_agent.__main__ as main
    marker = tmp_path / 'rejected'
    monkeypatch.setattr(main, 'REJECTED_FILE', str(marker))
    agent = Agent({'REDMINE_URL': 'http://127.0.0.1:1', 'AGENT_TOKEN': 'qbl_test', 'PRINTER': 'tcp://127.0.0.1:1'})
    assert [agent.token_rejected() for _ in range(6)] == [60, 120, 240, 480, 900, 900]
    assert marker.exists()
    agent.token_accepted()
    assert not marker.exists()
    assert agent.token_rejected() == 60


def test_recovers_when_the_token_is_accepted_again(tmp_path, monkeypatch):
    import label_agent.__main__ as main
    from label_agent.redmine import Unauthorized
    marker = tmp_path / 'rejected'
    monkeypatch.setattr(main, 'REJECTED_FILE', str(marker))
    monkeypatch.setattr(main, 'REJECTED_WAIT', 0.1)
    agent = Agent({'REDMINE_URL': 'http://127.0.0.1:1', 'AGENT_TOKEN': 'qbl_test', 'PRINTER': 'tcp://127.0.0.1:1'})
    seen = []

    def poll(_info):
        seen.append(marker.exists())
        if len(seen) <= 2:
            raise Unauthorized('Redmine rejected the agent token')
        return {'job': None, 'poll_seconds': 0.05}

    monkeypatch.setattr(agent.redmine, 'poll', poll)
    run_agent(agent, lambda: len(seen) >= 4)
    assert seen[:4] == [False, True, True, False]
    assert agent.rejections == 0


def picture_job(job_id, width, height=300):
    import base64
    import io
    from PIL import Image
    data = io.BytesIO()
    Image.new('1', (width, height), 1).save(data, 'PNG')
    return {'id': job_id, 'image': base64.b64encode(data.getvalue()).decode(), 'copies': 1}


def test_prints_roll_wide_pictures_on_a_label_printer(fake_printer):
    printer = fake_printer()
    redmine = FakeRedmine([picture_job(9, 696), picture_job(10, 576)])
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test',
                   'PRINTER': f'tcp://127.0.0.1:{printer.port}'})
    run_agent(agent, lambda: len(redmine.results) == 2)
    redmine.close()

    assert redmine.results[9] == {'status': 'printed', 'paper_mm': 31, 'pieces': 1}  # 300 dots + 2 x 35 margin
    # A receipt-wide picture doesn't fit the roll
    assert redmine.results[10]['status'] == 'failed'
    assert '696 dots wide' in redmine.results[10]['error']


def test_out_of_paper_is_reported_and_watched_more_often(fake_printer):
    from tests.conftest import status_bytes
    import label_agent.__main__ as main
    printer = fake_printer(status=status_bytes(errors1=0x01, media=0x00))  # no media
    redmine = FakeRedmine([{'id': 11, 'lines': ['SMITH', 'W1'], 'copies': 1}])
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test',
                   'PRINTER': f'tcp://127.0.0.1:{printer.port}'})
    run_agent(agent, lambda: 11 in redmine.results)
    redmine.close()

    assert redmine.polls[0]['agent']['paper'] == 'out'
    assert redmine.results[11]['status'] == 'failed'
    assert 'paper_mm' not in redmine.results[11]
    assert agent.paper == 'out'
    # While it's out, the next status check comes sooner than the usual minute
    import time
    assert agent.next_status_at - time.monotonic() <= main.PAPER_OUT_STATUS_EVERY


def test_paper_in_again_after_running_out(fake_printer):
    from tests.conftest import status_bytes
    printer = fake_printer(status=status_bytes(errors1=0x01, media=0x00))
    agent = Agent({'REDMINE_URL': 'http://127.0.0.1:1', 'AGENT_TOKEN': 'qbl_test',
                   'PRINTER': f'tcp://127.0.0.1:{printer.port}'})
    agent.check_printer()
    assert agent.agent_info()['paper'] == 'out'
    printer.status = status_bytes()
    agent.check_printer()
    assert agent.agent_info()['paper'] == 'ok'
