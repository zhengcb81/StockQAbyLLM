"""Seven-dimension real offline E2E suite for the public StockQA commands.

D1 main chain and wire protocol, D2 startup fail-fast, D3 kill/cold recovery,
D4 upstream truncation and corruption, D5 logging and disk dual failure,
D6 Windows native semantics, D7 clean installed wheel.

Every module here runs a real operating-system subprocess and a real local
provider socket; see :mod:`tests.integration.e2e_offline.harness`.
"""
