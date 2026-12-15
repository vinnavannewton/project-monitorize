/*
 * monitorize-kms-bridge: Minimal zero-copy DRM DMA-BUF bridge for Flatpak KMS capture.
 *
 * Runs on the host with CAP_SYS_ADMIN in its permitted set (cap_sys_admin+p) and
 * root:monitorize-kms 0750 permissions. Accepts a pre-connected SOCK_SEQPACKET
 * Unix domain socket fd (--fd N), exports DMA-BUF file descriptors for requested
 * DRM framebuffer IDs using raw kernel ioctls (no libdrm/glib/NSS dependencies),
 * and passes them back over SCM_RIGHTS.
 */

#define _GNU_SOURCE

#if __has_include(<libdrm/drm.h>)
#include <libdrm/drm.h>
#include <libdrm/drm_fourcc.h>
#include <libdrm/drm_mode.h>
#else
#include <drm/drm.h>
#include <drm/drm_fourcc.h>
#include <drm/drm_mode.h>
#endif
#include <errno.h>
#include <fcntl.h>
#include <linux/capability.h>
#include <linux/memfd.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/sysmacros.h>
#include <unistd.h>

#define KMS_BRIDGE_PROTOCOL_VERSION 1u
#define KMS_BRIDGE_MAX_CARD_MINOR 63u
#define KMS_BRIDGE_DRM_MAJOR 226u
#define KMS_BRIDGE_MAX_CURSOR_BYTES (16u * 1024u * 1024u)
#define KMS_BRIDGE_NO_FD 0xFFFFFFFFu

#define KMS_BRIDGE_REQ_FLAG_CURSOR (1u << 0)
#define KMS_BRIDGE_RESP_FLAG_CURSOR_MEMFD (1u << 0)

#ifndef DRM_CLOEXEC
#define DRM_CLOEXEC O_CLOEXEC
#endif

#ifndef DRM_RDWR
#define DRM_RDWR O_RDWR
#endif

#ifndef CAP_SYS_ADMIN
#define CAP_SYS_ADMIN 21
#endif

struct kms_bridge_req {
  uint32_t version;
  uint32_t card_minor;
  uint32_t fb_id;
  uint32_t flags;
};

struct kms_bridge_resp {
  int32_t status;
  uint32_t width;
  uint32_t height;
  uint32_t pixel_format;
  uint64_t modifier;
  uint32_t pitches[4];
  uint32_t offsets[4];
  uint32_t fd_index[4];
  uint32_t num_fds;
  uint32_t flags;
};

_Static_assert(sizeof(struct kms_bridge_req) == 16, "kms_bridge_req must be 16 bytes");
_Static_assert(sizeof(struct kms_bridge_resp) == 80, "kms_bridge_resp must be 80 bytes");

static int g_card_fds[KMS_BRIDGE_MAX_CARD_MINOR + 1];

static int xioctl(int fd, unsigned long req, void *arg) {
  int rc;
  do {
    rc = ioctl(fd, req, arg);
  } while (rc < 0 && errno == EINTR);
  return rc;
}

static bool has_cap_sys_admin_permitted(void) {
  struct __user_cap_header_struct hdr;
  struct __user_cap_data_struct data[2];
  memset(&hdr, 0, sizeof(hdr));
  memset(data, 0, sizeof(data));
  hdr.version = _LINUX_CAPABILITY_VERSION_3;
  hdr.pid = 0;
  if (syscall(SYS_capget, &hdr, data) != 0) {
    return false;
  }
  return (data[0].permitted & (1u << CAP_SYS_ADMIN)) != 0;
}

static int set_cap_sys_admin_effective(bool enable) {
  struct __user_cap_header_struct hdr;
  struct __user_cap_data_struct data[2];
  memset(&hdr, 0, sizeof(hdr));
  memset(data, 0, sizeof(data));
  hdr.version = _LINUX_CAPABILITY_VERSION_3;
  hdr.pid = 0;
  if (syscall(SYS_capget, &hdr, data) != 0) {
    return -errno;
  }
  if (enable) {
    if ((data[0].permitted & (1u << CAP_SYS_ADMIN)) == 0) {
      return -EPERM;
    }
    data[0].effective |= (1u << CAP_SYS_ADMIN);
  } else {
    data[0].effective &= ~(1u << CAP_SYS_ADMIN);
  }
  if (syscall(SYS_capset, &hdr, data) != 0) {
    return -errno;
  }
  return 0;
}

/*
 * Parse /etc/passwd and /etc/group directly without glibc NSS calls so this
 * binary can be statically linked without NSS runtime compatibility issues.
 */
static bool lookup_user_info(uid_t uid, char *name_out, size_t name_cap, gid_t *gid_out) {
  FILE *fp = fopen("/etc/passwd", "r");
  if (!fp) {
    return false;
  }
  char line[1024];
  bool found = false;
  while (fgets(line, sizeof(line), fp)) {
    char *p1 = strchr(line, ':');
    if (!p1) continue;
    char *p2 = strchr(p1 + 1, ':');
    if (!p2) continue;
    char *p3 = strchr(p2 + 1, ':');
    if (!p3) continue;
    char *p4 = strchr(p3 + 1, ':');
    if (!p4) continue;
    char *endptr = NULL;
    unsigned long parsed_uid = strtoul(p2 + 1, &endptr, 10);
    if (endptr != p3) continue;
    if ((uid_t) parsed_uid != uid) continue;
    unsigned long parsed_gid = strtoul(p3 + 1, &endptr, 10);
    if (endptr != p4) continue;
    size_t name_len = (size_t) (p1 - line);
    if (name_len == 0 || name_len >= name_cap) continue;
    memcpy(name_out, line, name_len);
    name_out[name_len] = '\0';
    *gid_out = (gid_t) parsed_gid;
    found = true;
    break;
  }
  fclose(fp);
  return found;
}

static bool user_in_monitorize_kms_group(uid_t uid) {
  if (uid == 0) {
    return true;
  }

  FILE *fp = fopen("/etc/group", "r");
  if (!fp) {
    return false;
  }
  char line[4096];
  bool allowed = false;
  while (fgets(line, sizeof(line), fp)) {
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
      line[--len] = '\0';
    }
    char *p1 = strchr(line, ':');
    if (!p1) continue;
    if ((size_t) (p1 - line) != strlen("monitorize-kms") ||
        memcmp(line, "monitorize-kms", strlen("monitorize-kms")) != 0) {
      continue;
    }
    char *p2 = strchr(p1 + 1, ':');
    if (!p2) continue;
    char *p3 = strchr(p2 + 1, ':');
    if (!p3) continue;
    char *endptr = NULL;
    unsigned long gr_gid = strtoul(p2 + 1, &endptr, 10);
    if (endptr != p3) continue;

    /* Check active session groups first (works with systemd-homed, LDAP, SSSD). */
    if (getgid() == (gid_t) gr_gid) {
      allowed = true;
      break;
    }
    int ngroups = getgroups(0, NULL);
    if (ngroups > 0 && ngroups <= 256) {
      gid_t groups[256];
      int got = getgroups(ngroups, groups);
      for (int i = 0; i < got; ++i) {
        if (groups[i] == (gid_t) gr_gid) {
          allowed = true;
          break;
        }
      }
      if (allowed) {
        break;
      }
    }

    /* Fall back to /etc/passwd + /etc/group member list for pre-logout usage. */
    char username[256];
    gid_t primary_gid = (gid_t) -1;
    if (!lookup_user_info(uid, username, sizeof(username), &primary_gid)) {
      break;
    }
    if (primary_gid == (gid_t) gr_gid) {
      allowed = true;
      break;
    }

    char *members = p3 + 1;
    while (*members) {
      char *comma = strchr(members, ',');
      size_t mlen = comma ? (size_t) (comma - members) : strlen(members);
      if (mlen == strlen(username) && memcmp(members, username, mlen) == 0) {
        allowed = true;
        break;
      }
      if (!comma) break;
      members = comma + 1;
    }
    break;
  }
  fclose(fp);
  return allowed;
}

static void maybe_drop_drm_master(int fd) {
  struct drm_auth auth;
  memset(&auth, 0, sizeof(auth));
  auth.magic = 0;
  int rc = xioctl(fd, DRM_IOCTL_AUTH_MAGIC, &auth);
  if (rc == 0 || errno == EINVAL || errno == ENOENT) {
    bool raised = (set_cap_sys_admin_effective(true) == 0);
    (void) xioctl(fd, DRM_IOCTL_DROP_MASTER, NULL);
    if (raised && set_cap_sys_admin_effective(false) != 0) {
      _exit(1);
    }
  }
}

static int get_card_fd(uint32_t card_minor) {
  if (card_minor > KMS_BRIDGE_MAX_CARD_MINOR) {
    return -EINVAL;
  }
  if (g_card_fds[card_minor] >= 0) {
    return g_card_fds[card_minor];
  }

  char path[64];
  int n = snprintf(path, sizeof(path), "/dev/dri/card%u", card_minor);
  if (n <= 0 || (size_t) n >= sizeof(path)) {
    return -EINVAL;
  }

  int fd = open(path, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
  if (fd < 0) {
    return -errno;
  }

  struct stat st;
  if (fstat(fd, &st) != 0) {
    int err = -errno;
    close(fd);
    return err;
  }
  if (!S_ISCHR(st.st_mode) || major(st.st_rdev) != KMS_BRIDGE_DRM_MAJOR || minor(st.st_rdev) != card_minor) {
    close(fd);
    return -ENODEV;
  }

  maybe_drop_drm_master(fd);
  g_card_fds[card_minor] = fd;
  return fd;
}

static void close_gem_handles(int card_fd, const uint32_t *handles, uint32_t count) {
  for (uint32_t i = 0; i < count; ++i) {
    if (handles[i] == 0) {
      continue;
    }
    struct drm_gem_close close_req;
    memset(&close_req, 0, sizeof(close_req));
    close_req.handle = handles[i];
    (void) xioctl(card_fd, DRM_IOCTL_GEM_CLOSE, &close_req);
  }
}

static int create_cursor_memfd_from_dumb(
    int card_fd, uint32_t handle, uint32_t pitch, uint32_t height, uint32_t offset) {
  if (pitch == 0 || height == 0) {
    return -EINVAL;
  }
  uint64_t mapped_size_64 = (uint64_t) pitch * (uint64_t) height;
  if (mapped_size_64 == 0 || mapped_size_64 > KMS_BRIDGE_MAX_CURSOR_BYTES) {
    return -EFBIG;
  }
  uint64_t total_size_64 = mapped_size_64 + (uint64_t) offset;
  if (total_size_64 > KMS_BRIDGE_MAX_CURSOR_BYTES) {
    return -EFBIG;
  }

  struct drm_mode_map_dumb map_req;
  memset(&map_req, 0, sizeof(map_req));
  map_req.handle = handle;
  if (xioctl(card_fd, DRM_IOCTL_MODE_MAP_DUMB, &map_req) != 0) {
    return -errno;
  }

  void *src = mmap(NULL, (size_t) total_size_64, PROT_READ, MAP_SHARED, card_fd, (off_t) map_req.offset);
  if (src == MAP_FAILED) {
    return -errno;
  }

  int mfd = (int) syscall(SYS_memfd_create, "monitorize-cursor", MFD_CLOEXEC);
  if (mfd < 0) {
    int err = -errno;
    munmap(src, (size_t) total_size_64);
    return err;
  }

  if (ftruncate(mfd, (off_t) mapped_size_64) != 0) {
    int err = -errno;
    close(mfd);
    munmap(src, (size_t) total_size_64);
    return err;
  }

  void *dst = mmap(NULL, (size_t) mapped_size_64, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0);
  if (dst == MAP_FAILED) {
    int err = -errno;
    close(mfd);
    munmap(src, (size_t) total_size_64);
    return err;
  }

  memcpy(dst, (const uint8_t *) src + offset, (size_t) mapped_size_64);
  munmap(dst, (size_t) mapped_size_64);
  munmap(src, (size_t) total_size_64);
  return mfd;
}

static int send_response(int sock_fd, const struct kms_bridge_resp *resp, const int *fds, uint32_t num_fds) {
  struct iovec iov;
  iov.iov_base = (void *) resp;
  iov.iov_len = sizeof(*resp);

  struct msghdr msg;
  memset(&msg, 0, sizeof(msg));
  msg.msg_iov = &iov;
  msg.msg_iovlen = 1;

  union {
    struct cmsghdr align;
    char buf[CMSG_SPACE(sizeof(int) * 4)];
  } cmsg_buf;

  if (num_fds > 0) {
    memset(&cmsg_buf, 0, sizeof(cmsg_buf));
    msg.msg_control = cmsg_buf.buf;
    msg.msg_controllen = CMSG_SPACE(sizeof(int) * num_fds);

    struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
    cmsg->cmsg_level = SOL_SOCKET;
    cmsg->cmsg_type = SCM_RIGHTS;
    cmsg->cmsg_len = CMSG_LEN(sizeof(int) * num_fds);
    memcpy(CMSG_DATA(cmsg), fds, sizeof(int) * num_fds);
  }

  ssize_t sent;
  do {
    sent = sendmsg(sock_fd, &msg, MSG_NOSIGNAL);
  } while (sent < 0 && errno == EINTR);
  return (sent == (ssize_t) sizeof(*resp)) ? 0 : -1;
}

static void handle_request(int sock_fd, const struct kms_bridge_req *req) {
  struct kms_bridge_resp resp;
  memset(&resp, 0, sizeof(resp));
  for (int i = 0; i < 4; ++i) {
    resp.fd_index[i] = KMS_BRIDGE_NO_FD;
  }

  if (req->version != KMS_BRIDGE_PROTOCOL_VERSION) {
    resp.status = -EPROTONOSUPPORT;
    (void) send_response(sock_fd, &resp, NULL, 0);
    return;
  }
  if (req->card_minor > KMS_BRIDGE_MAX_CARD_MINOR || req->fb_id == 0 ||
      (req->flags & ~KMS_BRIDGE_REQ_FLAG_CURSOR) != 0) {
    resp.status = -EINVAL;
    (void) send_response(sock_fd, &resp, NULL, 0);
    return;
  }

  int card_fd = get_card_fd(req->card_minor);
  if (card_fd < 0) {
    resp.status = card_fd;
    (void) send_response(sock_fd, &resp, NULL, 0);
    return;
  }

  uint32_t handles[4] = {0, 0, 0, 0};
  uint32_t pitches[4] = {0, 0, 0, 0};
  uint32_t offsets[4] = {0, 0, 0, 0};
  uint32_t width = 0;
  uint32_t height = 0;
  uint32_t pixel_format = DRM_FORMAT_XRGB8888;
  uint64_t modifier = DRM_FORMAT_MOD_INVALID;

  bool raised = (set_cap_sys_admin_effective(true) == 0);
  struct drm_mode_fb_cmd2 fb2;
  memset(&fb2, 0, sizeof(fb2));
  fb2.fb_id = req->fb_id;
  int rc = xioctl(card_fd, DRM_IOCTL_MODE_GETFB2, &fb2);
  int getfb_err = (rc == 0) ? 0 : errno;

  if (rc == 0) {
    width = fb2.width;
    height = fb2.height;
    pixel_format = fb2.pixel_format;
    modifier = (fb2.flags & DRM_MODE_FB_MODIFIERS) ? fb2.modifier[0] : DRM_FORMAT_MOD_INVALID;
    for (int i = 0; i < 4; ++i) {
      handles[i] = fb2.handles[i];
      pitches[i] = fb2.pitches[i];
      offsets[i] = fb2.offsets[i];
    }
  } else {
    struct drm_mode_fb_cmd fb1;
    memset(&fb1, 0, sizeof(fb1));
    fb1.fb_id = req->fb_id;
    rc = xioctl(card_fd, DRM_IOCTL_MODE_GETFB, &fb1);
    if (rc == 0) {
      width = fb1.width;
      height = fb1.height;
      if (fb1.depth == 32) {
        pixel_format = DRM_FORMAT_ARGB8888;
      } else if (fb1.depth == 30) {
        pixel_format = DRM_FORMAT_XRGB2101010;
      } else {
        pixel_format = DRM_FORMAT_XRGB8888;
      }
      modifier = DRM_FORMAT_MOD_INVALID;
      handles[0] = fb1.handle;
      pitches[0] = fb1.pitch;
      offsets[0] = 0;
    } else {
      getfb_err = errno;
    }
  }
  if (raised && set_cap_sys_admin_effective(false) != 0) {
    _exit(1);
  }

  if (rc != 0) {
    resp.status = -(getfb_err ? getfb_err : EIO);
    (void) send_response(sock_fd, &resp, NULL, 0);
    return;
  }

  if (handles[0] == 0) {
    resp.status = -EACCES;
    (void) send_response(sock_fd, &resp, NULL, 0);
    return;
  }

  uint32_t unique_handles[4] = {0, 0, 0, 0};
  int out_fds[4] = {-1, -1, -1, -1};
  uint32_t num_unique = 0;

  for (int i = 0; i < 4; ++i) {
    if (handles[i] == 0) {
      continue;
    }
    uint32_t existing = KMS_BRIDGE_NO_FD;
    for (uint32_t u = 0; u < num_unique; ++u) {
      if (unique_handles[u] == handles[i]) {
        existing = u;
        break;
      }
    }
    if (existing != KMS_BRIDGE_NO_FD) {
      resp.fd_index[i] = existing;
      continue;
    }
    unique_handles[num_unique] = handles[i];
    resp.fd_index[i] = num_unique;
    num_unique++;
  }

  int export_err = 0;
  for (uint32_t u = 0; u < num_unique; ++u) {
    struct drm_prime_handle prime;
    memset(&prime, 0, sizeof(prime));
    prime.handle = unique_handles[u];
    prime.flags = DRM_CLOEXEC;
    prime.fd = -1;
    if (xioctl(card_fd, DRM_IOCTL_PRIME_HANDLE_TO_FD, &prime) != 0 || prime.fd < 0) {
      export_err = errno ? errno : EIO;
      break;
    }
    out_fds[u] = prime.fd;
  }

  if (export_err == 0 && (req->flags & KMS_BRIDGE_REQ_FLAG_CURSOR) != 0 && num_unique >= 1) {
    uint64_t mapped_size_64 = (uint64_t) pitches[0] * (uint64_t) height;
    if (mapped_size_64 > 0 && mapped_size_64 <= KMS_BRIDGE_MAX_CURSOR_BYTES) {
      uint64_t probe_len_64 = mapped_size_64 + (uint64_t) offsets[0];
      if (probe_len_64 <= KMS_BRIDGE_MAX_CURSOR_BYTES) {
        void *probe = mmap(NULL, (size_t) probe_len_64, PROT_READ, MAP_SHARED, out_fds[0], 0);
        if (probe != MAP_FAILED) {
          munmap(probe, (size_t) probe_len_64);
        } else if (errno == ENOSYS) {
          int mfd = create_cursor_memfd_from_dumb(card_fd, unique_handles[0], pitches[0], height, offsets[0]);
          if (mfd >= 0) {
            close(out_fds[0]);
            out_fds[0] = mfd;
            offsets[0] = 0;
            resp.flags |= KMS_BRIDGE_RESP_FLAG_CURSOR_MEMFD;
          }
        }
      }
    }
  }

  close_gem_handles(card_fd, unique_handles, num_unique);

  if (export_err != 0) {
    for (uint32_t u = 0; u < num_unique; ++u) {
      if (out_fds[u] >= 0) {
        close(out_fds[u]);
      }
    }
    resp.status = -export_err;
    resp.num_fds = 0;
    for (int i = 0; i < 4; ++i) {
      resp.fd_index[i] = KMS_BRIDGE_NO_FD;
    }
    (void) send_response(sock_fd, &resp, NULL, 0);
    return;
  }

  resp.status = 0;
  resp.width = width;
  resp.height = height;
  resp.pixel_format = pixel_format;
  resp.modifier = modifier;
  for (int i = 0; i < 4; ++i) {
    resp.pitches[i] = pitches[i];
    resp.offsets[i] = offsets[i];
  }
  resp.num_fds = num_unique;

  (void) send_response(sock_fd, &resp, out_fds, num_unique);

  for (uint32_t u = 0; u < num_unique; ++u) {
    if (out_fds[u] >= 0) {
      close(out_fds[u]);
    }
  }
}

int main(int argc, char **argv) {
  signal(SIGPIPE, SIG_IGN);

  /* Ensure CAP_SYS_ADMIN is never left active in effective set at startup. */
  if (has_cap_sys_admin_permitted() && set_cap_sys_admin_effective(false) != 0) {
    return 1;
  }

  for (uint32_t i = 0; i <= KMS_BRIDGE_MAX_CARD_MINOR; ++i) {
    g_card_fds[i] = -1;
  }

  if (argc == 2 && strcmp(argv[1], "--version") == 0) {
    printf("monitorize-kms-bridge %u\n", KMS_BRIDGE_PROTOCOL_VERSION);
    return 0;
  }
  if (argc == 2 && strcmp(argv[1], "--check") == 0) {
    return (has_cap_sys_admin_permitted() && user_in_monitorize_kms_group(getuid())) ? 0 : 1;
  }

  if (argc != 3 || strcmp(argv[1], "--fd") != 0) {
    fprintf(stderr, "Usage: %s --fd <seqpacket-fd> | --version | --check\n", argv[0]);
    return 2;
  }

  char *endptr = NULL;
  errno = 0;
  long parsed_fd = strtol(argv[2], &endptr, 10);
  if (errno != 0 || endptr == argv[2] || *endptr != '\0' || parsed_fd < 0 || parsed_fd > 65535) {
    fprintf(stderr, "Invalid --fd argument\n");
    return 2;
  }
  int sock_fd = (int) parsed_fd;

  /*
   * Enforce monitorize-kms membership whenever running with privilege
   * (CAP_SYS_ADMIN permitted or root). Unprivileged test runs without
   * CAP_SYS_ADMIN cannot read DRM framebuffers anyway.
   */
  if ((has_cap_sys_admin_permitted() || geteuid() == 0) && !user_in_monitorize_kms_group(getuid())) {
    fprintf(stderr, "Caller is not a member of monitorize-kms\n");
    return 1;
  }

  int sock_type = 0;
  socklen_t sock_type_len = sizeof(sock_type);
  if (getsockopt(sock_fd, SOL_SOCKET, SO_TYPE, &sock_type, &sock_type_len) != 0 ||
      sock_type != SOCK_SEQPACKET) {
    fprintf(stderr, "Descriptor %d is not a SOCK_SEQPACKET socket\n", sock_fd);
    return 2;
  }

  for (;;) {
    struct kms_bridge_req req;
    struct iovec iov;
    iov.iov_base = &req;
    iov.iov_len = sizeof(req);

    struct msghdr msg;
    memset(&msg, 0, sizeof(msg));
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;

    ssize_t n;
    do {
      n = recvmsg(sock_fd, &msg, 0);
    } while (n < 0 && errno == EINTR);

    if (n == 0) {
      break;  /* Peer closed cleanly */
    }
    if (n < 0) {
      break;
    }

    if (n != (ssize_t) sizeof(req) || (msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) != 0) {
      struct kms_bridge_resp resp;
      memset(&resp, 0, sizeof(resp));
      resp.status = -EMSGSIZE;
      for (int i = 0; i < 4; ++i) {
        resp.fd_index[i] = KMS_BRIDGE_NO_FD;
      }
      if (send_response(sock_fd, &resp, NULL, 0) != 0) {
        break;
      }
      continue;
    }

    handle_request(sock_fd, &req);
  }

  for (uint32_t i = 0; i <= KMS_BRIDGE_MAX_CARD_MINOR; ++i) {
    if (g_card_fds[i] >= 0) {
      close(g_card_fds[i]);
    }
  }
  close(sock_fd);
  return 0;
}
