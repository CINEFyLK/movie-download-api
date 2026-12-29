class MovieboxError(Exception):
    """Error raised for provider, upstream, or stream resolution failures.

    Carries an HTTP-style status_code so the FastAPI layer can map it straight
    to a response, while non-web callers can just catch MovieboxError.
    """

    def __init__(self, detail: str, status_code: int = 502):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
