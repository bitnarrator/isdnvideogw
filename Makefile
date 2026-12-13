CFLAGS ?= -O2 -Wall -Wextra -std=gnu11
.PHONY: test test-vpair
e1.so: e1.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -fPIC -shared -o $@ $< $(LDFLAGS) -lpri -lpthread

tests/network.so: tests/network.c e1.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -fPIC -shared -o $@ $< $(LDFLAGS) -lpri -lpthread

test:
	python3 -m unittest discover -s tests -v

test-vpair: e1.so tests/network.so
	python3 -m tests.vpair $(VPAIR_ARGS)
