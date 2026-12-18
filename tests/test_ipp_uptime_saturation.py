"""Long-lived identities preserve the final representable IPP uptime."""

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_a_large_clock_jump_preserves_the_full_signed_integer_uptime_range(running_bridge):
    clock = [0]
    with running_bridge(clock=lambda: clock[0]) as address:
        for instant, expected in ((2147483646, 2147483646), (2147483647, 2147483647), (2147483648, 2147483647)):
            clock[0] = instant
            header, attributes = response_groups(_post(address, packet(11)))
            assert header[2] == 0
            assert attributes[4]["printer-up-time"] == (0x21, [expected])
