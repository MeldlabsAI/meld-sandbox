"""Incremental RFB 3.8 client-message framing for desktop input arbitration."""
import struct


class ClientFrames:
    """Separate handshake/display requests from keyboard, pointer and clipboard input.

    The guest x11vnc endpoint uses RFB 3.8 with None authentication behind the
    authenticated gateway. Unsupported messages fail closed instead of allowing
    unknown bytes to bypass the input gate. Handles fragmented/coalesced frames.
    """
    def __init__(self):
        self.buffer = bytearray()
        self.handshake = 14  # version(12), security selection(1), ClientInit(1)

    def feed(self, data):
        self.buffer.extend(data)
        if len(self.buffer) > 2 ** 20:
            raise ValueError("RFB message exceeds limit")
        messages = []
        if self.handshake and self.buffer:
            n = min(self.handshake, len(self.buffer))
            messages.append((False, bytes(self.buffer[:n])))
            del self.buffer[:n]
            self.handshake -= n
        while not self.handshake and self.buffer:
            kind = self.buffer[0]
            if kind in (0, 3, 4, 5, 150):
                size = {0: 20, 3: 10, 4: 8, 5: 6, 150: 10}[kind]
            elif kind == 2:
                if len(self.buffer) < 4:
                    break
                size = 4 + 4 * struct.unpack("!H", self.buffer[2:4])[0]
            elif kind == 6:
                if len(self.buffer) < 8:
                    break
                size = 8 + abs(struct.unpack("!i", self.buffer[4:8])[0])
            elif kind == 248:
                if len(self.buffer) < 9:
                    break
                size = 9 + self.buffer[8]
            elif kind == 251:
                if len(self.buffer) < 8:
                    break
                size = 8 + 16 * self.buffer[6]
            elif kind == 255:
                if len(self.buffer) < 2:
                    break
                if self.buffer[1] != 0:
                    raise ValueError("Unsupported QEMU client message")
                size = 12
            else:
                raise ValueError(f"Unsupported RFB client message: {kind}")
            if size > 2 ** 20:
                raise ValueError("RFB message exceeds limit")
            if len(self.buffer) < size:
                break
            messages.append((kind in (4, 5, 6, 251, 255), bytes(self.buffer[:size])))
            del self.buffer[:size]
        return messages
