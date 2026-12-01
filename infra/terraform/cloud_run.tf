locals {
  digest_job_name = "agentic-digest-job"
}

# Cloud Run Job v2 executing `agentic-emailer run` on a serverless container.
# Sized at 1 vCPU / 512 MiB to stay well within the GCP Always Free quota
# (180,000 vCPU-sec and 360,000 GiB-sec per month in Tier-1 regions).
resource "google_cloud_run_v2_job" "digest" {
  project             = var.project_id
  name                = local.digest_job_name
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = google_service_account.digest_runner.email
      max_retries     = 1
      timeout         = "600s"

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.docker.repository_id}/agentic-emailer:latest"
        args  = ["run"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        env {
          name  = "GOOGLE_GENAI_USE_VERTEXAI"
          value = var.use_vertex_ai ? "true" : "false"
        }

        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }

        env {
          name  = "GOOGLE_CLOUD_LOCATION"
          value = var.vertex_ai_location
        }

        env {
          name  = "MEMORY_BACKEND"
          value = "firestore"
        }

        env {
          name  = "SMTP_SENDER"
          value = var.smtp_sender
        }

        env {
          name  = "RESEARCH_MODEL"
          value = var.research_model
        }

        env {
          name  = "SYNTHESIS_MODEL"
          value = var.synthesis_model
        }

        env {
          name  = "CRITIC_MODEL"
          value = var.critic_model
        }

        env {
          name  = "OTEL_CLOUD_TRACE_ENABLED"
          value = "true"
        }

        env {
          name  = "LOG_FORMAT"
          value = "json"
        }

        env {
          name  = "PUBLIC_WEB_BASE_URL"
          value = google_cloud_run_v2_service.web.uri
        }

        env {
          name  = "SENDER_POSTAL_ADDRESS"
          value = var.sender_postal_address
        }

        env {
          name  = "BLOCKED_FEED_DOMAINS"
          value = var.blocked_feed_domains
        }

        env {
          name = "EMAIL_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.smtp_password.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "WEB_SIGNING_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.web_signing_secret.secret_id
              version = "latest"
            }
          }
        }

        dynamic "env" {
          for_each = var.use_vertex_ai ? [] : [1]
          content {
            name = "GEMINI_API_KEY"
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.gemini_api_key[0].secret_id
                version = "latest"
              }
            }
          }
        }
      }
    }
  }

  # Allow GitHub Actions deploy workflow to update the container image tag without Terraform drift.
  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
    ]
  }

  depends_on = [
    google_project_service.services["run.googleapis.com"],
    google_secret_manager_secret_iam_member.digest_runner_smtp_secret,
    google_secret_manager_secret_iam_member.digest_runner_gemini_secret,
    google_secret_manager_secret_iam_member.digest_runner_web_signing_secret,
  ]
}

# Scoped developer permission on ONLY agentic-digest-job so web-app-sa can trigger
# `run.jobs.runWithOverrides` for immediate Welcome Digests.
resource "google_cloud_run_v2_job_iam_member" "web_app_job_developer" {
  project  = var.project_id
  location = google_cloud_run_v2_job.digest.location
  name     = google_cloud_run_v2_job.digest.name
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.web_app.email}"
}

# Scoped invoker permission on ONLY this Cloud Run Job for Cloud Scheduler.
resource "google_cloud_run_v2_job_iam_member" "scheduler_invoker" {
  project  = var.project_id
  location = google_cloud_run_v2_job.digest.location
  name     = google_cloud_run_v2_job.digest.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler_invoker.email}"
}

# Single Cloud Scheduler job (<= 3 Always Free limit) triggering the Cloud Run Job daily.
resource "google_cloud_scheduler_job" "daily_digest" {
  project          = var.project_id
  region           = var.region
  name             = "daily-agentic-digest"
  description      = "Daily schedule invoking the Agentic Emailer Cloud Run Job."
  schedule         = var.schedule_cron
  time_zone        = var.schedule_timezone
  attempt_deadline = "320s"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "https://${var.region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${var.project_id}/jobs/${google_cloud_run_v2_job.digest.name}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler_invoker.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [
    google_project_service.services["cloudscheduler.googleapis.com"],
    google_cloud_run_v2_job_iam_member.scheduler_invoker,
  ]
}

# Cloud Run Service v2 executing `agentic-emailer web` for the self-service portal.
# Scale-to-zero (min_instance_count = 0, max_instance_count = 2) at 1 vCPU / 512 MiB
# to stay within GCP Always Free Tier-1 quotas in us-central1.
resource "google_cloud_run_v2_service" "web" {
  project             = var.project_id
  name                = "agentic-emailer-web"
  location            = var.region
  deletion_protection = false
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.web_app.email

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.docker.repository_id}/agentic-emailer:latest"
      args  = ["web"]

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = var.use_vertex_ai ? "true" : "false"
      }

      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }

      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.vertex_ai_location
      }

      env {
        name  = "GCP_REGION"
        value = var.region
      }

      env {
        name  = "MEMORY_BACKEND"
        value = "firestore"
      }

      env {
        name  = "CLOUD_RUN_JOB_NAME"
        value = local.digest_job_name
      }

      env {
        name  = "GOOGLE_OAUTH_CLIENT_ID"
        value = var.google_oauth_client_id
      }

      env {
        name  = "ADMIN_EMAILS"
        value = var.admin_emails
      }

      env {
        name  = "MAX_ACTIVE_PROFILES"
        value = tostring(var.max_active_profiles)
      }

      env {
        name  = "MAX_WELCOME_DIGESTS_PER_DAY"
        value = tostring(var.max_welcome_digests_per_day)
      }

      env {
        name  = "SMTP_SENDER"
        value = var.smtp_sender
      }

      env {
        name  = "MIN_AGE_YEARS"
        value = tostring(var.min_age_years)
      }

      env {
        name  = "SENDER_POSTAL_ADDRESS"
        value = var.sender_postal_address
      }

      env {
        name  = "OPERATOR_NAME"
        value = var.operator_name
      }

      env {
        name  = "DMCA_AGENT_NAME"
        value = var.dmca_agent_name
      }

      env {
        name  = "DMCA_AGENT_EMAIL"
        value = var.dmca_agent_email
      }

      env {
        name  = "BLOCKED_FEED_DOMAINS"
        value = var.blocked_feed_domains
      }

      env {
        name  = "LOG_FORMAT"
        value = "json"
      }

      env {
        name = "WEB_SIGNING_SECRET"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.web_signing_secret.secret_id
            version = "latest"
          }
        }
      }

      dynamic "env" {
        for_each = var.use_vertex_ai ? [] : [1]
        content {
          name = "GEMINI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.gemini_api_key[0].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  # Allow GitHub Actions deploy workflow to update the container image tag without Terraform drift.
  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
    ]
  }

  depends_on = [
    google_project_service.services["run.googleapis.com"],
    google_secret_manager_secret_iam_member.web_app_web_signing_secret,
    google_secret_manager_secret_iam_member.web_app_gemini_secret,
  ]
}

# Allow unauthenticated HTTPS access to the public self-service web portal.
resource "google_cloud_run_v2_service_iam_member" "web_public_invoker" {
  project  = var.project_id
  location = google_cloud_run_v2_service.web.location
  name     = google_cloud_run_v2_service.web.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
