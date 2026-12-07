/* The same native workload runs on the host and inside macOS Seatbelt. */
#include <arpa/inet.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>

static int failure(const char *operation) {
    if (errno == EPERM || errno == EACCES) {
        printf("TCP denied at %s\n", operation);
        return 77;
    }
    perror(operation);
    return 1;
}

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    socklen_t length = sizeof(address);
    int server = -1;
    if (strcmp(argv[1], "self") == 0) {
        server = socket(AF_INET, SOCK_STREAM, 0);
        if (server < 0) return failure("server socket");
        if (bind(server, (struct sockaddr *)&address, length) < 0) return failure("bind");
        if (listen(server, 1) < 0) return failure("listen");
        if (getsockname(server, (struct sockaddr *)&address, &length) < 0) return failure("getsockname");
    } else if (strcmp(argv[1], "connect") == 0) {
        address.sin_port = htons(atoi(argv[2]));
    } else {
        return 2;
    }
    int client = socket(AF_INET, SOCK_STREAM, 0);
    if (client < 0) return failure("client socket");
    if (connect(client, (struct sockaddr *)&address, length) < 0) return failure("connect");
    if (server >= 0 && accept(server, NULL, NULL) < 0) return failure("accept");
    puts("TCP allowed");
    return 0;
}
