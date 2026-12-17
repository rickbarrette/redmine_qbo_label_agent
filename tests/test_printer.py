import pytest

from label_agent.label import render
from label_agent.printer import (Printer, PrinterError, PrinterUnreachable, describe_status, paper_state,
                                 parse_address)
from tests.conftest import status_bytes


def label():
    return render(['SMITH', 'E1234'])


def test_parse_address():
    assert parse_address('tcp://192.168.0.100') == ('192.168.0.100', 9100)
    assert parse_address('192.168.0.100:9101') == ('192.168.0.100', 9101)


def test_raster_is_for_62mm_continuous_and_cuts():
    data = Printer('127.0.0.1').raster([label()])
    assert data.startswith(b'\x1bia\x01')  # raster mode
    assert b'\x1biz' in data            # media: 62mm
    assert data.endswith(b'\x1a')


def test_status_describes_media(fake_printer):
    printer = fake_printer()
    status = Printer('127.0.0.1', printer.port).status()
    assert describe_status(status) == 'Ready, 62mm continuous'


def test_prints_and_waits_for_the_printer(fake_printer):
    printer = fake_printer(after_print=[status_bytes(0x06, 0x01), status_bytes(0x01), status_bytes(0x01)])
    outcome = Printer('127.0.0.1', printer.port).print([label(), label()], timeout=5)
    assert outcome == 'printed'
    assert printer.received and b'\x1b\x69\x53' in printer.received[-1]


def test_printer_without_network_status_is_sent(fake_printer):
    printer = fake_printer(answers_status=False)
    assert Printer('127.0.0.1', printer.port).print([label()], timeout=3) == 'sent'


def test_printer_error_before_printing(fake_printer):
    printer = fake_printer(status=status_bytes(errors1=0x01))  # no media
    brother = Printer('127.0.0.1', printer.port)
    with pytest.raises(PrinterError) as error:
        brother.print([label()], timeout=3)
    assert 'Error' in str(error.value)
    assert brother.paper == 'out'


def test_paper_state(fake_printer):
    from brother_ql.reader import interpret_response
    assert paper_state(interpret_response(status_bytes())) == 'ok'
    assert paper_state(interpret_response(status_bytes(errors1=0x01))) == 'out'          # no media when printing
    assert paper_state(interpret_response(status_bytes(errors2=0x40))) == 'out'          # media can't be fed (end)
    assert paper_state(interpret_response(status_bytes(width=0, media=0x00))) == 'out'   # no roll in
    assert paper_state(interpret_response(status_bytes(errors2=0x10))) == 'ok'           # cover open: still a roll
    assert paper_state(None) == 'unknown'
    printer = fake_printer(status=status_bytes(errors1=0x01))
    brother = Printer('127.0.0.1', printer.port)
    brother.check()
    assert brother.paper == 'out'


def test_paper_used_on_a_continuous_roll():
    from PIL import Image
    printer = Printer('127.0.0.1')
    # A label is drawn along the roll (its width is its length); the roll feeds 35 dots before and after each
    assert printer.paper_used([Image.new('1', (600, 696), 1)] * 3) == (round(3 * (600 + 70) * 25.4 / 300), 3)
    # A roll-wide picture is as long as it is tall
    assert printer.paper_used([Image.new('1', (696, 1200), 1)]) == (round(1270 * 25.4 / 300), 1)


def test_paper_used_on_die_cut_labels():
    from PIL import Image
    assert Printer('127.0.0.1', label='29x90').paper_used([Image.new('1', (306, 991), 1)] * 2) == (186, 2)


def test_printer_error_while_printing(fake_printer):
    printer = fake_printer(after_print=[status_bytes(0x02, errors2=0x10)])  # cover open
    with pytest.raises(PrinterError):
        Printer('127.0.0.1', printer.port).print([label()], timeout=3)


def test_unreachable_printer():
    with pytest.raises(PrinterUnreachable):
        Printer('127.0.0.1', 1).status()


def test_roll_wide_pictures_are_not_turned(monkeypatch):
    from PIL import Image
    import label_agent.printer as printer_module
    seen = []
    real = printer_module.convert
    monkeypatch.setattr(printer_module, 'convert', lambda **kw: seen.append(kw['rotate']) or real(**kw))
    Printer('127.0.0.1').raster([Image.new('1', (696, 300), 1)])
    Printer('127.0.0.1').raster([label()])
    assert seen == ['0', '90']
