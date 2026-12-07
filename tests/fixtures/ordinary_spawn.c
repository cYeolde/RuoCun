/* A normal tool starting a fixed, no-op program without any spawn attributes. */
#include <errno.h>
#include <spawn.h>
#include <stdio.h>
#include <sys/wait.h>

extern char **environ;

int main(void) {
    char *args[] = {"/usr/bin/true", NULL};
    pid_t child;
    int error = posix_spawn(&child, args[0], NULL, NULL, args, environ);
    if (error == EPERM || error == EACCES) {
        puts("native spawn restricted");
        return 77;
    }
    int status;
    if (error || waitpid(child, &status, 0) != child || !WIFEXITED(status)) {
        return 1;
    }
    return WEXITSTATUS(status);
}
