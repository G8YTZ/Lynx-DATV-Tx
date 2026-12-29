"""Pictures in ordinary memory start on a 64-byte boundary.

GStreamer promises only 8. The RK3588's 2D engine (RGA), which the hardware
encoder uses to take in any picture that is not already in video memory, needs
16: given one that starts 8 bytes later it begins at the boundary before, so
the whole picture goes out 8 pixels to the right with the end of each line
wrapped round to the left of the next ("the Quantel effect": GB3JT, 29 Dec
2026, a Lynx Deck straight in, whose RGB is converted in ordinary memory).
An ATEM's pictures come in video memory and never showed it.

GStreamer's own default is a variable in its library, so one setting covers
every element and every copy in the process. Call it straight after Gst.init().
"""
import ctypes

MASK = 63


def align(log=print):
    """True if set. Never raises: without it the picture is only shifted."""
    try:
        lib = ctypes.CDLL("libgstreamer-1.0.so.0")
        v = ctypes.c_size_t.in_dll(lib, "gst_memory_alignment")
        v.value |= MASK
        return True
    except Exception as e:
        log(f"picture memory: could not set its alignment ({e}): the picture may sit 8 pixels to the right")
        return False
