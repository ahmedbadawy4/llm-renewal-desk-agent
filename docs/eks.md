# Running on Amazon EKS

`.github/workflows/deploy-eks.yml` builds the API and MCP server images, pushes them to ECR and installs `charts/renewal-desk` on an existing EKS cluster with `charts/renewal-desk/values-eks.yaml`. It is a reference setup. The AWS side (cluster, repositories, role) is yours to create; this page lists what it must contain.

## What gets installed

| Part | How |
| --- | --- |
| API | One pod, `ClusterIP` Service, `LLM_PROVIDER=mock` unless you set another provider (see below) |
| MCP server | Two pods, `ClusterIP` Service, internal ALB Ingress for `/mcp` only, HTTPS listener with your ACM certificate |
| PostgreSQL, MinIO, OTel collector, Prometheus | Pods of the release. State is in pod volumes, so it is lost on a restart. Use RDS and S3 for anything that must last |
| NetworkPolicy | MCP pods accept traffic from the release and the VPC CIDR set in `values-eks.yaml`, and send traffic only to the API, the collector and DNS |

The UI, Grafana and Ollama are off in `values-eks.yaml`. For a real model, set `app.llmProvider=openai` with `app.openaiApiKey`, or enable Ollama on a node with enough memory.

## What you create first

1. **An EKS cluster** with the [AWS Load Balancer Controller](https://kubernetes-sigs.github.io/aws-load-balancer-controller/) installed. The NetworkPolicy needs the VPC CNI network policy feature or another policy engine; with `mcp.networkPolicy.enabled=false` it is skipped.
2. **Two ECR repositories** in the cluster's region: `renewal-desk` and `renewal-desk-mcp`.
3. **An ACM certificate** for the host name you publish the MCP endpoint under, and a DNS record from that name to the ALB once it exists.
4. **An IAM role for GitHub Actions** whose trust policy allows `repo:ahmedbadawy4/llm-renewal-desk-agent:environment:eks` (the same pattern as `infra/terraform/github_oidc.tf`, with the environment name `eks`). It needs:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
       {
         "Effect": "Allow",
         "Action": [
           "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
           "ecr:CompleteLayerUpload", "ecr:PutImage"
         ],
         "Resource": [
           "arn:aws:ecr:REGION:ACCOUNT_ID:repository/renewal-desk",
           "arn:aws:ecr:REGION:ACCOUNT_ID:repository/renewal-desk-mcp"
         ]
       },
       {"Effect": "Allow", "Action": "eks:DescribeCluster", "Resource": "arn:aws:eks:REGION:ACCOUNT_ID:cluster/CLUSTER_NAME"}
     ]
   }
   ```

5. **Kubernetes access for that role**, limited to the release namespace:

   ```bash
   aws eks create-access-entry --cluster-name CLUSTER_NAME --principal-arn ROLE_ARN
   aws eks associate-access-policy --cluster-name CLUSTER_NAME --principal-arn ROLE_ARN \
     --policy-arn arn:aws:eks::aws:cluster-access-policy/AmazonEKSAdminPolicy \
     --access-scope type=namespace,namespaces=renewal-desk
   ```

6. **The namespace and the token Secret.** The workflow does not create them, so the role needs no cluster-wide rights:

   ```bash
   kubectl create namespace renewal-desk
   kubectl -n renewal-desk create secret generic renewal-desk-mcp-token --from-literal=token="$(openssl rand -hex 24)"
   ```

7. **A GitHub environment `eks`** with the variables `AWS_EKS_ROLE_ARN` (the role above) and `ACM_CERTIFICATE_ARN`.
8. **The VPC CIDR** in `values-eks.yaml` (`mcp.networkPolicy.ingressFrom`). The ALB in `ip` target mode reaches the pods from its subnets, and the file has a placeholder range.

## Deploy

Run the workflow from the Actions tab with the cluster name, region, namespace and the MCP host name. It builds both images tagged with the commit SHA, installs the chart and waits for the pods and the migration job. The ALB is `internal`, so reach it from inside the VPC.

Check it with the client in `mcp-server/e2e/check_deployment.py`:

```bash
MCP_URL=https://MCP_HOST MCP_TOKEN="$(kubectl -n renewal-desk get secret renewal-desk-mcp-token -o jsonpath='{.data.token}' | base64 -d)" \
  python mcp-server/e2e/check_deployment.py
```

Rotate the token by replacing the Secret and restarting the pods: `kubectl -n renewal-desk rollout restart deployment/renewal-desk-mcp`.

## What CI checks

| Check | Where |
| --- | --- |
| The chart renders with the defaults, ingress, MCP and the EKS values, and the manifests pass the Kubernetes 1.31 schemas | `helm` job |
| API, PostgreSQL, collector, Prometheus and two MCP replicas install on a kind cluster, and an MCP client checks authentication, the three tools, the metrics and the refusal of a bad vendor id | `kind` job |
| MCP server lint, types and unit tests, and the image build | `mcp-server` job |

The deploy workflow itself, the ALB Ingress, the NetworkPolicy enforcement and the IAM setup depend on your account and cluster and are not run in CI.
