#%PAM-1.0
# srvmon on RHEL, Rocky, AlmaLinux, CentOS: same rules as ssh password logins (SSSD/LDAP included).
auth       include      password-auth
# Accounts whose shell is not in /etc/shells (e.g. /sbin/nologin) may not log in.
account    required     pam_shells.so
account    include      password-auth
