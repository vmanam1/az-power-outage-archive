from providers.kubra import KubraStormCenterProvider


class SDGEProvider(KubraStormCenterProvider):
    """
    San Diego Gas & Electric. Public map: https://outage.sdge.com (a Kubra
    Storm Center view; IDs are in the map's requests to kubra.io).
    """

    STORM_CENTER_ID = "baefd37d-17f9-4bb7-befb-f2f2b38b8cb8"
    VIEW_ID = "031b05f7-e0fe-4bd0-98fa-a70f017e8a5e"

    def __init__(self):
        super().__init__("sdge")
