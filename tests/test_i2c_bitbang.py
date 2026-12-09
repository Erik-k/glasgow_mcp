"""Unit tests for the _I2C open-drain bit-bang layer (fake FPGA iface).

Fake model matches jtag_pinout semantics: o-bit set = drive LOW, oe-bit set =
output enabled; released lines read HIGH (board pull-ups assumed present).
"""
import asyncio

from glasgow_mcp.applets import _I2C


class FakeIface:
    """Records every (o, oe) command; get_i reflects the driven state."""

    def __init__(self):
        self.o = 0
        self.oe = 0
        self.log = []

    async def set_o(self, w):
        self.o = w & 0xFFFF

    async def set_oe(self, m):
        self.oe = m & 0xFFFF
        self.log.append((self.o, self.oe))

    async def wait(self):
        pass   # pacing command; fakes apply state immediately

    async def get_i(self):
        word = 0xFFFF                      # released lines read high (pull-ups)
        for b in range(16):
            if (self.oe >> b) & 1 and (self.o >> b) & 1:   # driven LOW
                word &= ~(1 << b)
        return word


class AckSlave(FakeIface):
    """ACKs every byte; pulls SDA low whenever the master releases it."""

    def __init__(self, sda_bit=0):
        super().__init__()
        self.sda_bit = sda_bit

    async def get_i(self):
        word = await super().get_i()
        if not (self.oe >> self.sda_bit) & 1:             # master released SDA
            word &= ~(1 << self.sda_bit)                  # slave drives it low
        return word


def test_start_stop():
    async def t():
        iface = FakeIface()
        bus = _I2C(iface, sda=0, scl=1)
        await bus.start()
        assert (iface.oe >> 0) & 1            # SDA driven low at end of START
        assert not (iface.oe >> 1) & 1        # SCL released (high via pull-up)
        await bus.stop()
        assert iface.oe == 0                  # both lines released after STOP
    asyncio.run(t())


def test_xfer_nack():
    async def t():
        iface = FakeIface()                   # no slave: released SDA reads high
        bus = _I2C(iface, sda=0, scl=1)
        ok, rx = await bus.xfer(0x50)
        assert ok is False                    # address NACKed
        assert rx == b""                      # no data phase after NACK
    asyncio.run(t())


def test_xfer_ack():
    async def t():
        iface = AckSlave(sda_bit=0)
        bus = _I2C(iface, sda=0, scl=1)
        ok, rx = await bus.xfer(0x50, b"\xAA", 2)
        assert ok is True                     # slave ACKed address + write byte
        assert rx == b"\x00\x00"              # slave held SDA low on read phase
    asyncio.run(t())
