// SPDX-License-Identifier: Apache-2.0
/*
Copyright (C) 2027 The Falco Authors.
Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
    http://www.apache.org/licenses/LICENSE-2.0
Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package main

import "testing"

func TestKernelRelease(t *testing.T) {
	tests := []struct {
		key  string
		arch string
		want string
	}{
		{"falco_almalinux_4.18.0-553.100.1.el8_10.x86_64_1.ko", "x86_64", "4.18.0-553.100.1.el8_10.x86_64"},
		{"falco_almalinux_4.18.0-553.100.1.el8_10.aarch64_1.ko", "aarch64", "4.18.0-553.100.1.el8_10.aarch64"},
		{"falco_amazonlinux2_4.14.101-91.76.amzn2.x86_64_1.o", "x86_64", "4.14.101-91.76.amzn2.x86_64"},
		{"falco_amazonlinux2_4.14.231-173.361.amzn2.x86_64.o", "x86_64", "4.14.231-173.361.amzn2.x86_64"},
		{"falco_ubuntu-generic_4.15.0-101-generic_102~16.04.1.ko", "x86_64", "4.15.0-101-generic"},
		{"falco_debian_5.10.0-10-amd64_1.o", "x86_64", "5.10.0-10-amd64"},
		{"falco_minikube_6.6.95_1_1.38.0.ko", "x86_64", "6.6.95"},
		{"falco_talos_5.15.102-talos_1_v1.3.6.o", "x86_64", "5.15.102-talos"},
		{"falco_bottlerocket_5.10.135_1_1.10.0-vmware.ko", "x86_64", "5.10.135"},
	}
	for _, tt := range tests {
		t.Run(tt.key, func(t *testing.T) {
			if got := kernelRelease(tt.key, tt.arch); got != tt.want {
				t.Errorf("kernelRelease(%q, %q) = %q, want %q", tt.key, tt.arch, got, tt.want)
			}
		})
	}
}
