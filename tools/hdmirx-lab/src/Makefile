# Out-of-tree build of Radxa's HDMI input driver with the lab settings.
obj-m := rk_hdmirx_lab.o
rk_hdmirx_lab-objs := rk_hdmirx.o rk_hdmirx_cec.o rk_hdmirx_hdcp.o
KDIR ?= /lib/modules/$(shell uname -r)/build

all:
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules
clean:
	$(MAKE) -C $(KDIR) M=$(CURDIR) clean
