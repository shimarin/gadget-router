PYTHON ?= python3
DESTDIR ?=

.PHONY: install check-deps test

check-deps:
	$(PYTHON) -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11 or newer is required"; import aiohttp; from importlib.metadata import version; v = tuple(int(n) for n in version("aiohttp").split(".")[:2]); assert (3, 10) <= v < (4, 0), "aiohttp >=3.10,<4 is required"'

install: check-deps
	install -d "$(DESTDIR)$(HOME)/.local/bin" "$(DESTDIR)$(HOME)/.config/systemd/user"
	install -m 755 gadget_router.py "$(DESTDIR)$(HOME)/.local/bin/gadget-router"
	install -m 644 systemd/gadget-router.service "$(DESTDIR)$(HOME)/.config/systemd/user/gadget-router.service"

test:
	$(PYTHON) -m unittest discover -s tests -v
