// Command ge-tailnet connects a private Unix socket to one peer on one ephemeral node.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"os"
	"strings"
	"time"

	"tailscale.com/ipn/store/mem"
	"tailscale.com/tsnet"
)

// bridge forwards encrypted TLS bytes without terminating the client's session.
func bridge(node *tsnet.Server, conn net.Conn, address string) {
	defer conn.Close()
	peer, err := node.Dial(context.Background(), "tcp", address)
	if err != nil {
		return
	}
	defer peer.Close()
	go func() { io.Copy(peer, conn); peer.Close() }()
	io.Copy(conn, peer)
}

// main accepts credentials only on stdin and exits when the parent closes the pipe.
func main() {
	var cfg struct{ Key, Host, Port, Dir, Name string }
	if json.NewDecoder(os.Stdin).Decode(&cfg) != nil || !strings.HasPrefix(cfg.Key, "tskey-auth-") {
		return
	}
	node := &tsnet.Server{Dir: cfg.Dir, Store: new(mem.Store), Hostname: cfg.Name, AuthKey: cfg.Key, Ephemeral: true,
		UserLogf: func(string, ...any) {}, Logf: func(string, ...any) {}}
	defer node.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	status, err := node.Up(ctx)
	if err != nil {
		return
	}
	// Only a peer advertised by this tailnet can supply the destination.
	address := ""
	for _, peer := range status.Peer {
		if strings.EqualFold(peer.DNSName, cfg.Host+".") && len(peer.TailscaleIPs) > 0 {
			address = net.JoinHostPort(peer.TailscaleIPs[0].String(), cfg.Port)
			break
		}
	}
	if address == "" {
		return
	}
	listener, err := net.Listen("unix", cfg.Dir+"/peer")
	if err != nil {
		return
	}
	defer listener.Close()
	go func() { io.Copy(io.Discard, os.Stdin); listener.Close() }()
	fmt.Println("ready")
	for {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		go bridge(node, conn, address)
	}
}
