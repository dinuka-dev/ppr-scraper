"""Source-operation failures translated by shared service boundaries."""


class SourceError(Exception):
    """Base failure raised by a registered source operation."""


class SourceListingNotFoundError(SourceError):
    """The source has no listing for the supplied stable listing ID."""


class SourceUpstreamError(SourceError):
    """The source could not be accessed or interpreted."""


class SourceNotIntegratedError(SourceError):
    """The source adapter has not yet been connected to the service seam."""
