#!/usr/bin/env bash

# A host address or service can redirect even an explicit host. A port selects the socket file.
libpq_destination_overrides=(PGHOSTADDR PGSERVICE PGSERVICEFILE PGPORT)

# Keep the caller's authentication settings while binding the selected socket or URI.
clear_libpq_destination_overrides() {
  unset "${libpq_destination_overrides[@]}"
}
