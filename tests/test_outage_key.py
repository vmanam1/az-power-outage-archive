import unittest

from dashboard.filters import get_outage_key


def _outage(**fields):
    base = {"provider": "tep", "latitude": 32.2226, "longitude": -110.9747,
            "start_time": "2026-12-04 11:00:00 MST"}
    base.update(fields)
    return base


class OutageKeyTests(unittest.TestCase):
    def test_incident_id_identifies_an_outage(self):
        a = _outage(provider="mohave", incident_id="351675")
        b = _outage(provider="mohave", incident_id="351675", latitude=35.0)
        self.assertEqual(get_outage_key(a), get_outage_key(b))

    def test_event_status_does_not_merge_outages(self):
        # TEP and UES put the outage's status in "event"; two different
        # restored outages must stay two outages.
        a = _outage(event="Restored")
        b = _outage(event="Restored", latitude=32.3, start_time="2026-12-04 15:00:00 MST")
        self.assertNotEqual(get_outage_key(a), get_outage_key(b))

    def test_status_change_keeps_the_same_outage(self):
        # The same outage seen as "Unplanned" and later "Restored" is one outage.
        self.assertEqual(get_outage_key(_outage(event="Unplanned")),
                         get_outage_key(_outage(event="Restored")))


if __name__ == "__main__":
    unittest.main()
