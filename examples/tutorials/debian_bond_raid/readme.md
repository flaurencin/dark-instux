# Context

This guide provides an example recipe for building a Debian image with dark-instux, intended as a development and testing sandbox - not for production use. The workflow is validated on a Proxmox 9.2 VM.

## Build/rebuild code

```bash
uv tool install --reinstall . && sudo dark-instux build --distro debian --storage raid1-lvm --image vm-test.img --rebuild
#if the build fails due to "permission denied" when removing a directory, remove it manually
```

## deploy blank vm on proxmox

On this example 7 network device and 2 disk of 50 Gib and two disk of 33 gib, with UEFI

```bash
# Assign disks with explicit serial numbers
qm set 106 --virtio0 <your_storage_pool>:vm-106-disk-0,iothread=1,size=50G,serial=MONSERIALA
qm set 106 --virtio1 <your_storage_pool>:vm-106-disk-1,iothread=1,size=50G,serial=MONSERIALB
qm set 106 --virtio2 <your_storage_pool>:vm-106-disk-2,iothread=1,size=32G,serial=MONSERIALC
qm set 106 --virtio3 <your_storage_pool>:vm-106-disk-3,iothread=1,size=32G,serial=MONSERIALD
# create local dir storage
mkdir /var/lib/vz/images/106
```

enrich your recipe (host.yml and storage.yml) with disk and network device serial number

## Mounting the image for inspection/modification

```bash
# Create a loop device and display its name
sudo losetup -fP --show vm-test.img
# Example output: /dev/loop0

# Mount the 2nd partition (usually the root filesystem)
sudo mount /dev/loop0p2 /mnt/iso

# ... make your changes in /mnt/iso ...
vim /mnt/iso/host.yml
vim /mnt/iso/storage.yml
# Cleanly unmount
sudo umount /mnt/iso
```

## Finalize

> Upload your image `vm-test.img` in this example, on iso storage

```bash
# eventually (here we use cephFS storage) mv to local storage.
mv /mnt/pve/cephfs/template/iso/vm-test.img /var/lib/vz/images/106
# set usb device
qm set 106 --args '-drive id=stick,if=none,format=raw,file=/var/lib/vz/images/106/vm-test.img -device usb-storage,drive=stick'
# ensure final config is "ok"
qm config 106
```

> start your vm, open console, type Escape to enter boot menu, boot from USB device and just wait for the installation.
