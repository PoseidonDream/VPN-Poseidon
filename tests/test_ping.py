"""The ping from this computer to each server (measure_ping), and the order Connect
tries servers in. Local stand-ins play the servers.
Usage: python -I tests/test_ping.py FreeVPN.pyw"""
import importlib.machinery, os, socket, sys, tempfile, threading, types
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["HOME"] = os.environ["APPDATA"] = tempfile.mkdtemp()
mod = importlib.machinery.SourceFileLoader("freevpn", sys.argv[1]).load_module()
results = []
def check(name, cond, extra=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, extra, flush=True)

def server(proto, port, host="here", score=0):
    return mod.Server(host=host, ip="127.0.0.1", score=score, ping=None, speed_bps=0, country="X",
                      country_code="X", sessions=0, uptime_ms=0, operator="", config="",
                      proto=proto, address="127.0.0.1", port=port)

# TCP servers: opening a connection is one round trip.
listener = socket.create_server(("127.0.0.1", 0)); port = listener.getsockname()[1]
ms = mod.measure_ping(server("TCP", port))
check("TCP: a server that's there answers", ms is not None and 1 <= ms < 1500, ms)
listener.close()
check("TCP: a closed port doesn't", mod.measure_ping(server("TCP", port)) is None)

# UDP servers: OpenVPN's first packet, which an OpenVPN server answers.
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); udp.bind(("127.0.0.1", 0)); port = udp.getsockname()[1]
got = []
def answer():
    data, sender = udp.recvfrom(2048); got.append(data); udp.sendto(bytes([8 << 3]), sender)
helper = threading.Thread(target=answer, daemon=True); helper.start()
ms = mod.measure_ping(server("UDP", port)); helper.join(2)
check("UDP: an OpenVPN server answers", ms is not None and 1 <= ms < 1500, ms)
check("UDP: what's sent is OpenVPN's first packet (hard reset, key 0, no acks, packet 0)",
      got and len(got[0]) == 14 and got[0][0] == 7 << 3 and got[0][9:] == bytes(5), got)
check("UDP: a server that doesn't answer", mod.measure_ping(server("UDP", port), timeout=0.3) is None)
udp.close()
check("unknown kind of server: not measured", mod.measure_ping(server("?", 1)) is None)

# The real list: every server knows where it connects to.
servers = mod.parse_server_list(open(os.path.join(HERE, "fixtures", "servers.csv"), encoding="utf-8").read())
check("every server in the list has its address and port", all(s.address and s.port for s in servers))

# All at once (the app replaces measure_ping the same way in tests).
a, b, c, d = (server("TCP", 1, host=h) for h in "abcd")
fake = {"a": 250, "b": 60, "c": 80}          # d doesn't answer
real, mod.measure_ping = mod.measure_ping, lambda s, timeout=0: fake.get(s.host)
mod.measure_pings([a, b, c, d])
mod.measure_ping = real
check("measure_pings fills in every server", [s.my_ping for s in (a, b, c, d)] == [250, 60, 80, None])

def best_first(good, mode="all", no_discord=()):
    app = types.SimpleNamespace(_good_keys=lambda: [mod.App._key(s) for s in good], _key=mod.App._key, mode=mode,
                                _no_discord=lambda: {mod.App._key(s): when for when, s in enumerate(no_discord)})
    app._best_order = lambda: mod.App._best_order(app)
    return [s.host for s in mod.App._best_first(app, [a, b, c, d])]
check("Connect: the closest first, those that didn't answer last", best_first([]) == list("bcad"), best_first([]))
check("...one that worked before counts as 30 ms closer", best_first([c, a]) == list("cbad"), best_first([c, a]))
check("...but not if it didn't answer this time", best_first([d])[-1] == "d", best_first([d]))
check("Discord only: servers that couldn't reach Discord last, the longest ago first", best_first([b], "discord", [c, b]) == list("adcb"), best_first([b], "discord", [c, b]))
check("...Everything doesn't mind", best_first([], "all", [c, b]) == list("bcad"))
print("\n%d/%d passed" % (sum(results), len(results))); sys.exit(0 if all(results) else 1)
