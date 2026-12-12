package main

import (
	"context"
	"io"
	"net"
	"testing"
	"time"
)

// delayedDial lets a test hold the dial until the client disconnects.
type delayedDial struct {
	started chan struct{}
	release chan net.Conn
}

// Dial waits for the test peer or client cancellation.
func (d delayedDial) Dial(ctx context.Context, _, _ string) (net.Conn, error) {
	close(d.started)
	select {
	case peer := <-d.release:
		if peer == nil {
			return nil, io.EOF
		}
		return peer, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// TestDisconnectCancelsDial closes a client after it has started its handshake.
func TestDisconnectCancelsDial(t *testing.T) {
	client, local := net.Pipe()
	d := delayedDial{make(chan struct{}), make(chan net.Conn)}
	done := make(chan struct{})
	go func() { bridge(d, local, "peer"); close(done) }()
	<-d.started
	client.Close()
	select {
	case <-done:
	case <-time.After(250 * time.Millisecond):
		d.release <- nil
		t.Fatal("disconnected client left dial running")
	}
}

// TestBridgeKeepsClientHello sends TLS data before the dial succeeds.
func TestBridgeKeepsClientHello(t *testing.T) {
	client, local := net.Pipe()
	remote, peer := net.Pipe()
	defer client.Close()
	defer remote.Close()
	d := delayedDial{make(chan struct{}), make(chan net.Conn)}
	go bridge(d, local, "peer")
	<-d.started
	client.SetDeadline(time.Now().Add(500 * time.Millisecond))
	remote.SetDeadline(time.Now().Add(500 * time.Millisecond))
	if _, err := client.Write([]byte("hello")); err != nil {
		t.Fatal(err)
	}
	d.release <- peer
	got := make([]byte, 5)
	if _, err := io.ReadFull(remote, got); err != nil || string(got) != "hello" {
		t.Fatal(err, string(got))
	}
}
