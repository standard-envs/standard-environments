"""Business logic, kept out of the routers.

Routers translate HTTP to calls and exceptions to status codes; everything that
decides *what happens* lives here. The practical test: the worker imports
`services.*` and never imports a router.
"""
