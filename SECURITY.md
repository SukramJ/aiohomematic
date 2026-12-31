# Security policy

## Supported versions

Only the latest release of `aiohomematic` receives fixes. The integration
[Homematic(IP) Local for OpenCCU](https://github.com/SukramJ/homematicip_local)
pins a version and takes a fix over with a release of its own.

## Reporting a security problem

Report it privately through GitHub:
<https://github.com/SukramJ/aiohomematic/security/advisories/new>.
Do not open a public issue. Include the version (`aiohomematic.const.VERSION`),
the kind of CCU and the interface concerned, and the steps or the message that
reproduce it. Remove passwords, session ids, serial numbers and addresses of
your own system first; a log, a session recording or an export can contain them.

## Scope

In scope is what one of these can do to a program that uses this library, or to
the devices and credentials it holds:

- a peer on the network, or a web page in a user's browser, that reaches the
  XML-RPC callback server;
- a CCU that is compromised or imitated, through its answers and callbacks;
- a name, an address or a value from outside that changes a ReGa script, a path
  or a log;
- a credential that is sent to another system or written to a log, an export or
  a file.

The workflows and requirements that build and publish `aiohomematic` and
`aiohomematic-test-support` are in scope too, and so is a release that does not
match the tag it names.

Out of scope: the firmware of the CCU, and the configuration and code of the
program that uses the library. The callback protocol of the CCU carries no
authentication, and plain HTTP can be read and changed on its path. TLS and the
check of the certificate are off by default and are turned on in the
configuration.
