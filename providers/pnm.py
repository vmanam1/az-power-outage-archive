from providers.kubra import KubraStormCenterProvider


class PNMProvider(KubraStormCenterProvider):
    """
    PNM (Public Service Company of New Mexico). Public map:
    https://outagemap.pnm.com (a Kubra Storm Center view; IDs are in the
    map's requests to kubra.io).
    """

    STORM_CENTER_ID = "b6fe87bc-3c82-4afe-b7f0-7eee93a32dfa"
    VIEW_ID = "92a8c818-17ed-401d-89be-73e5ae60ee5b"

    def __init__(self):
        super().__init__("pnm")
