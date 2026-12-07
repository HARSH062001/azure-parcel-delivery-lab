# Validation and closeout

## Thumbnail monitoring

Application Insights showed a successful thumbnail invocation at 06:40:43 UTC and a controlled failed invocation at 08:44:20 UTC on 5 December 2026. The metric alert fired at 08:46:22 UTC and resolved at 08:53:19 UTC, with an email received for each state. The two real emails were verified separately from the action group's sample notification.

![Application Insights Observability Agent showing one successful and one failed thumbnail invocation](../evidence/thumbnail-invocations.png)

## Networking

The initial Azure VM deployment hit a regional vCPU family quota of zero. After the quota increased to two, the Ubuntu VM deployed. A live NSG check found a custom inbound SSH rule that allowed any source. Switching that rule to deny produced a failed TCP connection from the Windows test client. A higher-priority rule for the client's public IPv4 address restored TCP access, then SSH key authentication confirmed the VM hostname and username. The temporary SSH exception, VM, disk, network interface, public IP, NSG, virtual network and Azure SSH public-key resource were removed.

## Governance and billing

Azure showed project, environment and owner tags on the resource group and the main application resources. Several auxiliary monitoring and identity resources did not carry that full tag set. The resource group had no locks or policy assignments reported by the scoped checks. The monthly resource-group budget was A$15 and its recorded spend on 7 December 2026 was A$0.14. Recorded cost can lag recent usage, so this figure is a snapshot. The hosted application and its monitoring resources were retained for demonstration.
