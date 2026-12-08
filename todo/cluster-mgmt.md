# Cluster management script for deploying, patching, and activating cluster


## overview and patching

The goal of this session will be the create a script called `cluster.py` that will have many options for the management of deployment of the cluster of sparks. importantly, this script will not concern itself with
the actual llm inference. the scope will be bundling the environment and dependencies, patching code when a full environment rebuild is unnecessary, deploying the code from my local dev machine (x86) to the head DGX Spark (ARM64) and then to the worker nodes, building and patching the environment on those machines, reporting errors, and activating the docker containers. Currently, I have to use the build_bundle.sh script to build the bundle, and then rsync it to the head node. from there, I need to distribute to the other nodes, and then build separately on all, and then activate separetely on all. For the building on the local machine, the current script works very well, so when we fold it into cluster, let's preserve most if not all of it's functionality. for patching, I want to change things a bit. I want to, for patches, to just bundle up all of the source code. We can patch if we don't need a fresh docker image or python dependencies. The vllm-ray-image is the largest thing by far, so we could even have an option to include python deps if we added or removed any. We should be able to patch even if we don't have the same 'base'. we should just have a ledger of hashes of all the items we aren't updating, so we know if we are dealing with somehing that isn't quite the same and needs to be rejected.

## commands on the worker nodes

on the head node, we can obviously just use native bash commands. on the worker nodes, we have to use ssh forwarded bash commands. since the ips, hostnames, and number of nodes are liable to change, I am thinking we have a master config file that describes thing like the hostname, ip address, and locations for building, patching, etc. nothing that is liable to change should be hardcoded, node wise. they should also be easy to swap out or edit. we should easily be able to iterate through the config file so that we can do more or less nodes at will. there will be a default 'master' config, but we should be able to provide a different config if say we want to use a subset of the cluster for some tests. we should also be able to configure the head node, so if the head node in the config matches the node we are running the command on, we cna just run native bash commands. this should mean that the head node for the tests are configurable.

## sending to cluster

for sending the bundles, patches, etc to the cluster, we only have access to the head from the dev machine. we can send the packages to /opt/shared, which is a shared dir between all the nodes, so we don't have to redistribute to all the nodes. From the head node, we will be ssh'd in, we can run the cluster script with a different sub-command in order to `build` or `patch`. We also have an external disk that we use, and since the transfer speeds are quicker on the disk than rsync, I would like an option to provide arguments for where to send the package when sending from my dev machine.

## pulling results from the cluster.

We should have a subcommand for pulling results from the cluster to another location. I should be able to run the command and provide either just the source path of the results directory from an experiment and the results will be rsync'd to the directory on my local machine we are currently in, or give a src and dst directory, or we should just be able to sync the results, so pull any directories under the `results` on the cluster head that we don't have locally to our resutls direcotyr, careful to not overwrite anything. 

## activating docker containers

We will use the ssh commands to activate the docker image and start things up to join the cluster in the command. By default, these commands (`start`, `restart`, `status`, `stop`) should run on all nodes, but we should be able to specify specific nodes to send it to.

## logging. 
for any errors or logs coming from other nodes, we should capture them and sort them by node so that we don't get overlapping logs from different nodes, and display them sequentially.


# Overall goal
I want to never have to pull up an interactive terminal on a non-head node, and deploy, patch, activate, restart, deactivate the docker nodes from the head node with easy commands.

## agent
if there is anything you feel is missing or needs clarification before you begin writing a formal design doc, ask. For the design/implementation doc, I want you to make a list of all the subcommands, options, etc for the script. it should be like a tree showing all possible invocations (you don't have to enemurate every single node). you should also show a sample config file based on the current cluster. this master script should essentially fold into itself and wrap the ray node starting logic, deploying, building, patching logic. that will all then be deprecated and no longer needed. for any 'frontend' activities, we should use this script and it's subcommands. for launching the actual experimental runs, that will be different and we will continue using the scripts we have now. but for the scope I have described, this will be the way we do things.
