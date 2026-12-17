// Test client for scripts/test_keyboard.sh: connects to SOCKET COUNT times from this one process, sends PING on
// each connection and prints each reply line. The release helper's peer check sees this binary's code identity
// (linker-signed ad hoc, identifier = its file name), so the test builds it under different names.
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

int main(int argc, char** argv) {
  if (argc != 3) {
    fprintf(stderr, "usage: %s SOCKET COUNT\n", argv[0]);
    return 2;
  }
  signal(SIGPIPE, SIG_IGN);  // a refused peer may be closed on before it writes
  for (int i = 0, count = atoi(argv[2]); i < count; i++) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    strncpy(addr.sun_path, argv[1], sizeof addr.sun_path - 1);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0 || connect(fd, (struct sockaddr*)&addr, sizeof addr) != 0) {
      perror("connect");
      return 1;
    }
    (void)!write(fd, "PING\n", 5);
    char buf[256];
    size_t n = 0;
    ssize_t r;
    while (n < sizeof buf - 1 && (r = read(fd, buf + n, sizeof buf - 1 - n)) > 0) {
      n += (size_t)r;
      if (memchr(buf, '\n', n)) break;
    }
    buf[n] = 0;
    printf("%s", n ? buf : "(no reply)\n");
    close(fd);
  }
  return 0;
}
