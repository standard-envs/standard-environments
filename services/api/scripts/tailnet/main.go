// Command ge-tailnet connects a private Unix socket to one peer on one ephemeral node.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"strings"
	"time"

	"tailscale.com/ipn/store/mem"
	"tailscale.com/tsnet"
)

// dialer opens a stream to the selected tailnet peer.
type dialer interface {
	Dial(context.Context, string, string) (net.Conn, error)
}

// bridge forwards encrypted TLS bytes without terminating the client's session.
func bridge(node dialer, conn net.Conn, address string) {
	defer conn.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	// Buffer the local TLS ClientHello while dialing. EOF cancels a stalled dial.
	hello := make(chan []byte, 1)
	go func() {
		data, err := io.ReadAll(conn)
		if !errors.Is(err, os.ErrDeadlineExceeded) {
			cancel()
		}
		hello <- data
	}()
	peer, err := node.Dial(ctx, "tcp", address)
	if err != nil {
		return
	}
	defer peer.Close()
	// Interrupt the pending read, then give the live stream its normal deadline.
	if conn.SetReadDeadline(time.Now()) != nil {
		return
	}
	data := <-hello
	if ctx.Err() != nil || conn.SetReadDeadline(time.Time{}) != nil {
		return
	}
	if len(data) > 0 {
		if _, err = peer.Write(data); err != nil {
			return
		}
	}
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
		fmt.Println("join") // the key opened no network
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
		fmt.Println("peer") // the network shows this key no such machine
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
