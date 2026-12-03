# Hoedus ConnectX-7 failure postmortem

On October 27, 2026, Hoedus, an ASUS GX10 used for two-node inference benchmarks, twice lost PCIe access to its ConnectX-7 interconnect on separate boots. Both PCIe root ports (`0000:00:00.0` and `0002:00:00.0`) logged fatal Surprise Down (`SDES`) errors in both events. The cause of the link drops remains unknown.

## Timeline

All times are on October 27 in Eastern Daylight Time (UTC−04:00).

| Time | Recorded event |
| --- | --- |
| 11:53:58–11:55:08 | Hoedus rebooted after all four remote direct memory access (RDMA) links passed morning preflight. The two-node inference startup check stopped before inference measurements began. The cause of this reboot is unknown. |
| 13:01:20–13:01:31 | In the first PCIe failure, the kernel logged `Uncorrectable (Fatal)` and `[ 5] SDES` on both root ports. The network service reported loss of carrier on two interfaces. |
| 13:03:10–13:03:13 | After reboot, the kernel detected all four ConnectX-7 functions and reported all four RDMA links active. |
| 13:34:55–13:34:56 | Both root ports again logged fatal `SDES` errors. The `mlx5_core` driver reported `PCI slot is unavailable` on both paths. |
| 13:38:06–13:38:58 | The driver logged `health recovery flow aborted, PCI reads still not working` on both paths. Both root ports logged `AER: subordinate device reset failed` and `AER: device recovery failed`. |

## System configuration

- BIOS `GX10DGX.0106.2026.0707.0731`, Ubuntu 24.04.5 LTS, and Linux kernel `7.0.0-1019-nvidia` on Arm64.
- ConnectX-7 firmware `28.50.1002` with firmware board ID (PSID) `NVD0000000087`. At the 13:03 boot, both PCIe links negotiated `32.0 GT/s` at `x4`.

## Journal commands and excerpts

### First PCIe failure

```bash
sudo journalctl --list-boots --no-pager | tail -8
sudo journalctl -b -1 --no-pager -o short-iso-precise | tail -160
sudo journalctl -b -1 -k --no-pager -o short-iso-precise | tail -120
```

```text
2026-10-27T13:01:20.002631-04:00 cisc-hoedus kernel: pcieport 0000:00:00.0: AER: Uncorrectable (Fatal) error message received from 0000:00:00.0
2026-10-27T13:01:20.976933-04:00 cisc-hoedus kernel: pcieport 0002:00:00.0: AER: Uncorrectable (Fatal) error message received from 0002:00:00.0
2026-10-27T13:01:20.977272-04:00 cisc-hoedus kernel: pcieport 0000:00:00.0:    [ 5] SDES                   (First)
2026-10-27T13:01:20.977310-04:00 cisc-hoedus kernel: pcieport 0002:00:00.0:    [ 5] SDES                   (First)
2026-10-27T13:01:20.977688-04:00 cisc-hoedus kernel: mlx5_core 0002:01:00.0: mlx5_error_sw_reset:257:(pid 201): PCI channel offline, stop waiting for NIC IFC
2026-10-27T13:01:20.977731-04:00 cisc-hoedus kernel: mlx5_core 0000:01:00.0: mlx5_error_sw_reset:257:(pid 199): PCI channel offline, stop waiting for NIC IFC
2026-10-27T13:01:22.512788-04:00 cisc-hoedus systemd-networkd[1389]: enP2p1s0f0np0: Lost carrier
2026-10-27T13:01:31.905940-04:00 cisc-hoedus systemd-networkd[1389]: enp1s0f0np0: Lost carrier
```

### Reboot and second PCIe failure

```bash
sudo journalctl -k -b -1 --no-pager | grep -Ei 'mlx5|pcie|aer|sdes|bert|hotplug|fatal|watchdog'
```

```text
Oct 27 13:03:10 cisc-hoedus kernel: mlx5_core 0000:01:00.0: firmware version: 28.50.1002
Oct 27 13:03:10 cisc-hoedus kernel: mlx5_core 0000:01:00.0: 126.028 Gb/s available PCIe bandwidth (32.0 GT/s PCIe x4 link)
Oct 27 13:03:12 cisc-hoedus kernel: mlx5_core 0002:01:00.0 roceP2p1s0f0: Port: 1 Link ACTIVE
Oct 27 13:03:12 cisc-hoedus kernel: mlx5_core 0002:01:00.1 roceP2p1s0f1: Port: 1 Link ACTIVE
Oct 27 13:03:13 cisc-hoedus kernel: mlx5_core 0000:01:00.0 rocep1s0f0: Port: 1 Link ACTIVE
Oct 27 13:03:13 cisc-hoedus kernel: mlx5_core 0000:01:00.1 rocep1s0f1: Port: 1 Link ACTIVE
Oct 27 13:34:55 cisc-hoedus kernel: pcieport 0000:00:00.0: AER: Uncorrectable (Fatal) error message received from 0000:00:00.0
Oct 27 13:34:55 cisc-hoedus kernel: pcieport 0002:00:00.0: AER: Uncorrectable (Fatal) error message received from 0002:00:00.0
Oct 27 13:34:55 cisc-hoedus kernel: pcieport 0000:00:00.0:    [ 5] SDES                   (First)
Oct 27 13:34:55 cisc-hoedus kernel: pcieport 0002:00:00.0:    [ 5] SDES                   (First)
Oct 27 13:34:55 cisc-hoedus kernel: mlx5_core 0002:01:00.1: print_health_info:432:(pid 66874): PCI slot is unavailable
Oct 27 13:34:56 cisc-hoedus kernel: mlx5_core 0000:01:00.1: print_health_info:432:(pid 0): PCI slot is unavailable
Oct 27 13:38:06 cisc-hoedus kernel: mlx5_core 0002:01:00.1: mlx5_health_try_recover:343:(pid 162): health recovery flow aborted, PCI reads still not working
Oct 27 13:38:07 cisc-hoedus kernel: mlx5_core 0000:01:00.1: mlx5_health_try_recover:343:(pid 116236): health recovery flow aborted, PCI reads still not working
Oct 27 13:38:08 cisc-hoedus kernel: pcieport 0000:00:00.0: AER: subordinate device reset failed
Oct 27 13:38:09 cisc-hoedus kernel: pcieport 0000:00:00.0: AER: device recovery failed
Oct 27 13:38:32 cisc-hoedus kernel: pcieport 0002:00:00.0: AER: subordinate device reset failed
Oct 27 13:38:58 cisc-hoedus kernel: pcieport 0002:00:00.0: AER: device recovery failed
```

## Observed Outcomes

While these logs where only captured one time, the behavior of the device suspected to be resulting from these logs was observed many times. Under distributed LLM inference benchmarking ('Hoedus' being connected to another node 'Diya' via QSFP cables to facilitate RDMA data transfer), Hoedus would suddenly, without any apparent specific trigger (other than being under load, though the specific model running didn't seem to matter) simply turn off. The machine would then, again with seemingly no pattern, either remain entirely dead, or reboot itself where it would attempt to post multiple times (again, no apparent pattern as to how many post attempts, though the most common I observed was two failed attempts, and a third successful). Upon diagnosing the machine, there were no kernel logs suggesting the machine should have or was going to shut down. It was as if the power cable had been suddenly pulled from the machine itself. It took quite some digging to unearth the logs presented previously. Upon testing 'Diya' paired with another Asus Spark, all was well, and we have not encountered the same error since. Upon testing 'Hoedus' as a solo machine, with no network connection other than wifi, tests were performed successfully, and we have not reproduced the same behavior since disconnecting it from other machines.
