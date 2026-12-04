from providers.coop import CoopOutageMapProvider


class ED3Provider(CoopOutageMapProvider):
    """
    Electrical District No. 3 (Maricopa, AZ).

    ED3 moved its public outage map to NISC's hosted outage map
    (https://ed3online.outagemap.coop) around Sept 1, 2026. Its old OMS
    mobile XML service (ww3.ed3online.org/OMSWebMap/...) stopped answering
    then, so every run since has timed out. The new map serves the same
    static JSON as the other co-ops, so the shared reader handles it.

    The provider name stays "ed3" so snapshots continue in data/ed3/.
    """

    # https://ed3online.outagemap.coop
    SLUG = "ed3online"

    def __init__(self):
        super().__init__("ed3")
