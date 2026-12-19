import struct


def entry(x=10, y=10):
    return struct.pack("!hhIH", x, y, 0, 0)


def keydown(key, modifiers=0, button=1):
    return struct.pack("!HHH", key, modifiers, button)


def repeat(key, count=1, modifiers=0, button=1):
    return struct.pack("!HHHH", key, modifiers, count, button)
