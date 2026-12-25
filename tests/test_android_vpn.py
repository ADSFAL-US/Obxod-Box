import sys
import types
import unittest
from unittest.mock import patch

import android_vpn


class _FakeCaps:
    def __init__(self, capabilities, transports):
        self._capabilities = set(capabilities)
        self._transports = set(transports)

    def hasCapability(self, cap):
        return cap in self._capabilities

    def hasTransport(self, transport):
        return transport in self._transports


class _FakeCM:
    def __init__(self, caps):
        self._caps = caps

    def getActiveNetwork(self):
        return object() if self._caps is not None else None

    def getNetworkCapabilities(self, network):
        return self._caps


class _FakeContext:
    def __init__(self, cm):
        self._cm = cm

    def getSystemService(self, name):
        return self._cm


class _FakeActivity:
    def __init__(self, cm):
        self._ctx = _FakeContext(cm)

    def getApplicationContext(self):
        return self._ctx


def _fake_java(activity):
    mod = types.ModuleType("java")

    class _MainActivity:
        singletonThis = activity

    def jclass(name):
        if name == "org.beeware.android.MainActivity":
            return _MainActivity
        raise AssertionError(name)

    mod.jclass = jclass
    return mod


class ActiveNetworkTests(unittest.TestCase):
    def _call(self, caps):
        activity = _FakeActivity(_FakeCM(caps))
        with patch.object(android_vpn, "_available", return_value=True), \
                patch.dict(sys.modules, {"java": _fake_java(activity)}):
            return android_vpn.active_network()

    def test_wifi_has_internet_capability(self):
        # NET_CAPABILITY_INTERNET == 12, TRANSPORT_WIFI == 1
        caps = _FakeCaps({12}, {1})
        self.assertEqual(self._call(caps), ("wifi", True))

    def test_cellular_has_internet_capability(self):
        # TRANSPORT_CELLULAR == 0
        caps = _FakeCaps({12}, {0})
        self.assertEqual(self._call(caps), ("cellular", True))

    def test_supl_only_is_not_internet(self):
        # NET_CAPABILITY_SUPL == 1 не означает наличие интернета
        caps = _FakeCaps({1}, {1})
        self.assertEqual(self._call(caps), (None, False))

    def test_no_network(self):
        self.assertEqual(self._call(None), (None, False))


if __name__ == "__main__":
    unittest.main()


class IsMeteredTests(unittest.TestCase):
    def _call(self, caps):
        activity = _FakeActivity(_FakeCM(caps))
        with patch.object(android_vpn, "_available", return_value=True), \
                patch.dict(sys.modules, {"java": _fake_java(activity)}):
            return android_vpn.is_metered()

    def test_not_metered_when_capability_present(self):
        # NET_CAPABILITY_NOT_METERED == 11, INTERNET == 12
        caps = _FakeCaps({11, 12}, {1})
        self.assertIs(self._call(caps), False)

    def test_metered_when_capability_absent(self):
        caps = _FakeCaps({12}, {0})
        self.assertIs(self._call(caps), True)

    def test_none_when_unavailable(self):
        with patch.object(android_vpn, "_available", return_value=False):
            self.assertIsNone(android_vpn.is_metered())
