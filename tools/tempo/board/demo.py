# TEMPO demo for the Tiny Tapeout demo board (ETR, RP2350, TT SDK). MicroPython.
# Not run on hardware yet; the driver it uses is tested against the RTL
# (test/system/test_rp2040_host_rtl.py).
#
# On the PC: assemble a program (thread 1 programs sit at word address 0x200).
#     mkdir -p build
#     python -m tools.tempo.asm fw/examples/uart_echo.s -o build/uart_echo.bin
#     python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
# Copy the driver, this script and the images to the board:
#     mpremote fs mkdir :lib
#     mpremote fs cp tools/tempo/rp2040_host.py :lib/rp2040_host.py
#     mpremote fs cp tools/tempo/board/demo.py :demo.py
#     mpremote fs cp build/uart_echo.bin :uart_echo.bin
#     mpremote fs cp build/blink.bin :blink.bin
# Run (get_tt() below makes the SDK object itself: it probes the board first if
# main.py has not, as can be the case when mpremote starts a fresh interpreter):
#     mpremote run tools/tempo/board/demo.py          # uart_echo, runs until stopped
# or at the REPL:
#     import demo
#     demo.run("blink.bin")                           # one thread, halts by itself
#     demo.run("uart_echo.bin", pc1=0x200)            # two threads
# uart_echo wants a 115200 8N1 adapter: its TX to pin 19 = ui_in[3], its RX
# from pin 10 = uo_out[2] (docs/info.md). DIP switches 1-3 off, and no
# other driver on ui_in[0..2].

from rp2040_host import TempoHost


def get_tt():
    """The SDK object. main.py probes the board (DemoboardDetect.probe()) before
    it builds one; a fresh interpreter where main.py has not run has to do that
    itself, or the SDK cannot read the shuttle index and does not find the
    project. probe() makes every RP GPIO an input, so it is skipped once done."""
    from ttboard.boot.demoboard_detect import DemoboardDetect
    from ttboard.demoboard import DemoBoard
    if DemoboardDetect.CarrierPresent is None:
        DemoboardDetect.probe()
    return DemoBoard.get()


def run(path, pc1=None, tt=None, wait_ms=2000, delay_us=2):
    """Boot the chip, load path, run it and print the status.

    pc1: word address of thread 1's code (0x200 for uart_echo.bin), or None
    for a one-thread program. delay_us is the SPI half-bit time. Returns the
    TempoHost (host.stop() stops it)."""
    if tt is None:
        tt = get_tt()
    host = TempoHost.from_tt(tt, delay_us)
    host.boot()                         # enable, 50 MHz clock, reset, ID check
    print("ID ok: TEMP")
    n = host.load_bin(path)             # also reads the image back and compares
    print("loaded", n, "words from", path)
    if pc1 is not None:
        host.set_pc1(pc1)
    host.run(True, pc1 is not None)
    print("running; STATUS = 0x%08x" % host.get_status())
    if pc1 is None:
        if host.wait_halted(0, timeout_ms=wait_ms):
            print("thread 0 halted, code", host.haltcode(0), "(0 = success)")
        else:
            print("thread 0 still running after", wait_ms, "ms")
    print("STATUS = 0x%08x" % host.get_status())
    return host


if __name__ == "__main__":
    run("uart_echo.bin", pc1=0x200)
