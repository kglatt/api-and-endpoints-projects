"""A runnable sandbox of the fictional Harbor Pay platform. Standard library only.

It implements the external merchant API and the internal service and admin APIs from the
OpenAPI specs in projects/01 and projects/02, on top of a small SQLite database whose
stored-procedure layer is written as Python functions that each run in one transaction.
All data is synthetic and the code is a portfolio project, not a production system.
"""
