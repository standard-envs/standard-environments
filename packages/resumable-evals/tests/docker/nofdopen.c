/* Test only: an fdopen that always fails, as when it cannot allocate its FILE. */
#include <errno.h>
#include <stdio.h>

FILE *fdopen(int fd, const char *mode) {
    (void)fd; (void)mode;
    errno = ENOMEM;
    return NULL;
}
