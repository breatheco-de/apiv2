import base64
import hashlib
import logging
import pathlib
import re
import uuid
from urllib.parse import urlparse

import frontmatter
import markdown
from django.contrib.auth.models import AnonymousUser, User
from django.db import models
from django.db.models import Q
from django.template.loader import get_template
from django.utils import timezone
from slugify import slugify

from breathecode.admissions.models import Academy, SyllabusVersion
from breathecode.assessment.models import Assessment
from breathecode.talent_development.models import StageCompetency

from .signals import asset_readme_modified, asset_saved, asset_slug_modified, asset_status_updated, asset_title_modified
from .utils import AssetErrorLogType, get_base_path_from_readme_url

__all__ = ["AssetTechnology", "Asset", "AssetAlias", "AssetFlag", "ContentSite"]
logger = logging.getLogger(__name__)

PUBLIC = "PUBLIC"
UNLISTED = "UNLISTED"
PRIVATE = "PRIVATE"
VISIBILITY = (
    (PUBLIC, "Public"),
    (UNLISTED, "Unlisted"),
    (PRIVATE, "Private"),
)
SORT_PRIORITY = (
    (1, 1),
    (2, 2),
    (3, 3),
)

LANG_MAP = {
    "en": "english",
    "es": "spanish",
    "it": "italian",
}


class SyllabusVersionProxy(SyllabusVersion):

    class Meta:
        proxy = True


class AssetTechnology(models.Model):
    slug = models.SlugField(max_length=200, unique=True, help_text="Technologies are unified within all 4geeks.com")
    title = models.CharField(max_length=200, blank=True)
    lang = models.CharField(
        max_length=2, blank=True, default=None, null=True, help_text="Leave blank if will be shown in all languages"
    )
    parent = models.ForeignKey("self", on_delete=models.SET_NULL, default=None, blank=True, null=True)
    is_deprecated = models.BooleanField(
        default=False, help_text="If True, the technology will be programmatically deleted."
    )
    featured_asset = models.ForeignKey("Asset", on_delete=models.SET_NULL, default=None, blank=True, null=True)
    featured_course = models.ForeignKey(
        "marketing.Course",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        help_text="The featured course for this technology",
    )
    visibility = models.CharField(
        max_length=20,
        choices=VISIBILITY,
        default=UNLISTED,
        help_text="If public, the front-end will generate a landing page. If unlisted, it won't have a landing page but will be shown in assets. If private, it won't be shown anywhere of the front-end.",
    )

    description = models.TextField(null=True, blank=True, default=None)
    icon_url = models.URLField(null=True, blank=True, default=None, help_text="Image icon to show on website")
    sort_priority = models.IntegerField(
        null=False,
        choices=SORT_PRIORITY,
        blank=False,
        default=3,
        help_text="Priority to sort technology (1, 2, or 3): One is more important and goes first than three.",
    )

    marketing_information = models.JSONField(
        null=True, blank=True, default=None, help_text="JSON structure for marketing information"
    )

    def __str__(self):
        return self.title

    @classmethod
    def get_or_create(cls, tech_slug):
        _slug = slugify(tech_slug).lower()
        technology = cls.objects.filter(slug__iexact=_slug).first()
        if technology is None:
            technology = cls(slug=_slug, title=tech_slug)
            technology.save()

        # Parent technologies will merge similar ones like: reactjs and react.js together.
        if technology.parent is not None:
            technology = technology.parent

        return technology

    def clean(self):
        self.validate()

    def validate(self):
        if self.is_deprecated and self.parent is None:
            raise Exception("You cannot mark a technology as deprecated if it doesn't have a parent technology")


class ContentSite(models.Model):
    """
    ContentSite defines the domain and configuration for a category's content site.
    Used to generate URLs for asset references in markdown.
    """

    domain_url = models.URLField(help_text="Base domain URL for the content site (e.g., https://content.4geeks.com)")
    title = models.CharField(max_length=200)
    auto_generate_previews = models.BooleanField(
        default=False, help_text="Whether to automatically generate preview images"
    )
    preview_generation_url = models.URLField(
        null=True, blank=True, default=None, help_text="URL endpoint for generating preview images (will be POSTed to)"
    )
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, help_text="The academy this content site belongs to")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self):
        return f"{self.title} ({self.domain_url})"


class AssetCategory(models.Model):

    def __init__(self, *args, **kwargs):
        super(AssetCategory, self).__init__(*args, **kwargs)
        self.__old_slug = self.slug

    slug = models.SlugField(max_length=200)
    title = models.CharField(max_length=200)
    lang = models.CharField(max_length=2, help_text="E.g: us, es, it")
    description = models.TextField(null=True, blank=True, default=None)
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE)

    all_translations = models.ManyToManyField("self", blank=True)

    # Ideal for generating blog post thumbnails
    auto_generate_previews = models.BooleanField(default=False)
    preview_generation_url = models.URLField(
        null=True, blank=True, default=None, help_text="Will be POSTed to get preview image"
    )

    visibility = models.CharField(max_length=20, choices=VISIBILITY, default=PUBLIC)

    content_site = models.ForeignKey(
        ContentSite,
        on_delete=models.CASCADE,
        related_name="categories",
        help_text="The content site this category is associated with",
        null=True,
        blank=True,
        default=None,
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self):
        return self.slug

    def save(self, *args, **kwargs):

        if self.__old_slug != self.slug:
            # Prevent multiple keywords with same slug
            cat = AssetCategory.objects.filter(slug=self.slug, academy=self.academy).exclude(id=self.id).first()
            if cat is not None:
                raise Exception(f"Category with slug {self.slug} already exists on this academy")

        super().save(*args, **kwargs)


class KeywordCluster(models.Model):

    def __init__(self, *args, **kwargs):
        super(KeywordCluster, self).__init__(*args, **kwargs)
        self.__old_slug = self.slug

    slug = models.SlugField(max_length=200)
    title = models.CharField(max_length=200)
    lang = models.CharField(max_length=2, help_text="E.g: en, es, it")
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE)
    visibility = models.CharField(max_length=20, choices=VISIBILITY, default=PUBLIC)
    landing_page_url = models.URLField(
        blank=True, null=True, default=None, help_text="All keyword articles must point to this page"
    )
    is_deprecated = models.BooleanField(
        default=False,
        help_text="Used when you want to stop using this cluster, all previous articles will be kept but no new articles will be assigned",
    )

    is_important = models.BooleanField(default=True)
    is_urgent = models.BooleanField(default=True)

    internal_description = models.TextField(
        default=None, null=True, blank=True, help_text="How will be this cluster be used in the SEO strategy"
    )

    optimization_rating = models.FloatField(
        null=True, blank=True, default=None, help_text="Automatically filled (1 to 100)"
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self):
        return self.slug

    def save(self, *args, **kwargs):

        if self.__old_slug != self.slug:
            # Prevent multiple keywords with same slug
            cluster = KeywordCluster.objects.filter(slug=self.slug, academy=self.academy).first()
            if cluster is not None:
                raise Exception(f"Cluster with slug {self.slug} already exists on this academy")

        super().save(*args, **kwargs)


class AssetKeyword(models.Model):

    def __init__(self, *args, **kwargs):
        super(AssetKeyword, self).__init__(*args, **kwargs)
        self.__old_slug = self.slug

    slug = models.SlugField(max_length=200)
    title = models.CharField(max_length=200)
    lang = models.CharField(max_length=2, help_text="E.g: en, es, it")

    cluster = models.ForeignKey(KeywordCluster, on_delete=models.SET_NULL, default=None, blank=True, null=True)

    expected_monthly_traffic = models.FloatField(
        null=True, blank=True, default=None, help_text="You can get this info from Ahrefs or GKP"
    )
    difficulty = models.FloatField(null=True, blank=True, default=None, help_text="From 1 to 100")
    is_important = models.BooleanField(default=True)
    is_urgent = models.BooleanField(default=True)

    academy = models.ForeignKey(Academy, on_delete=models.CASCADE)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self):
        return self.slug

    def save(self, *args, **kwargs):

        if self.__old_slug != self.slug:
            # Prevent multiple keywords with same slug and make category mandatory
            keyword = AssetKeyword.objects.filter(slug=self.slug, academy=self.academy).first()
            if keyword is not None:
                raise Exception(f"Keyword with slug {self.slug} already exists on this academy")

        super().save(*args, **kwargs)


PROJECT = "PROJECT"
STARTER = "STARTER"
EXERCISE = "EXERCISE"
LESSON = "LESSON"
QUIZ = "QUIZ"
VIDEO = "VIDEO"
ARTICLE = "ARTICLE"
TYPE = (
    (PROJECT, "Project"),
    (STARTER, "Starter Template"),
    (EXERCISE, "Exercise"),
    (QUIZ, "Quiz"),
    (LESSON, "Lesson"),
    (VIDEO, "Video"),
    (ARTICLE, "Article"),
)

BEGINNER = "BEGINNER"
EASY = "EASY"
INTERMEDIATE = "INTERMEDIATE"
HARD = "HARD"
DIFFICULTY = (
    (HARD, "Hard"),
    (INTERMEDIATE, "Intermediate"),
    (EASY, "Easy"),
    (BEGINNER, "Beginner"),
)

NOT_STARTED = "NOT_STARTED"
PLANNING = "PLANNING"
WRITING = "WRITING"
DRAFT = "DRAFT"
OPTIMIZED = "OPTIMIZED"
PUBLISHED = "PUBLISHED"
ASSET_STATUS = (
    (NOT_STARTED, "Not Started"),
    (PLANNING, "Planning"),
    (WRITING, "Writing"),
    (DRAFT, "Draft"),
    (OPTIMIZED, "Optimized"),
    (PUBLISHED, "Published"),
)

SKILLS_SOURCE_FILE = "FILE"
SKILLS_SOURCE_INHERITED = "INHERITED"
SKILLS_SOURCE = (
    (SKILLS_SOURCE_FILE, "File"),
    (SKILLS_SOURCE_INHERITED, "Inherited"),
)

ASSET_SYNC_STATUS = (
    ("PENDING", "Pending"),
    ("ERROR", "Error"),
    ("OK", "Ok"),
    ("WARNING", "Warning"),
    ("NEEDS_RESYNC", "Needs Resync"),
)


class Asset(models.Model):

    def __init__(self, *args, **kwargs):
        super(Asset, self).__init__(*args, **kwargs)
        # Never use self.slug / self.title / … here: with .only() / .defer() those fields are
        # deferred and touching them runs refresh_from_db → from_db → __init__ → RecursionError.
        _d = self.__dict__
        self.__old_slug = _d.get("slug")
        self.__old_title = _d.get("title")
        self.__old_status = _d.get("status")
        self.__old_readme_raw = _d.get("readme_raw")

    slug = models.SlugField(
        max_length=200,
        unique=True,
        help_text="Asset must be unique within the entire database because they could be published into 4geeks.com (shared among all academies)",
        db_index=True,
    )
    title = models.CharField(max_length=200, blank=True, db_index=True)
    lang = models.CharField(
        max_length=2, blank=True, null=True, default=None, help_text="E.g: en, es, it", db_index=True
    )

    all_translations = models.ManyToManyField("self", blank=True)
    technologies = models.ManyToManyField(AssetTechnology, blank=True)
    skills = models.ManyToManyField(
        "talent_development.Skill",
        through="AssetSkill",
        blank=True,
        related_name="assets",
        help_text="Synced from the asset source file (learn.json, frontmatter or quiz json), read only",
    )
    skills_source = models.CharField(
        max_length=10,
        choices=SKILLS_SOURCE,
        null=True,
        blank=True,
        default=None,
        help_text="FILE if the source file declares skills, INHERITED if they were copied from a translation, "
        "empty if the source file never declared skills",
    )

    category = models.ForeignKey(
        AssetCategory,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )

    url = models.URLField(null=True, blank=True, default=None)
    solution_url = models.URLField(null=True, blank=True, default=None)
    preview = models.URLField(
        null=True, blank=True, default=None, help_text="This preview will be used when shared in social media"
    )
    preview_in_tutorial = models.URLField(
        null=True, blank=True, default=None, help_text="Used in 4geeks.com before the tutorial is about to start"
    )
    description = models.TextField(null=True, blank=True, default=None)
    requirements = models.TextField(
        null=True,
        blank=True,
        default=None,
        help_text="Brief for the copywriters, mainly used to describe what this lessons needs to be about",
    )

    learnpack_id = models.IntegerField(
        null=True, blank=True, default=None, help_text="LearnPack ID of the asset, used for better integration"
    )

    learnpack_deploy_url = models.URLField(
        null=True,
        blank=True,
        default=None,
        help_text="Only applies to LearnPack tutorials that have been published in the LearnPack cloud",
    )

    template_url = models.CharField(
        null=True,
        blank=True,
        default=None,
        max_length=500,
        help_text="This template will be used to open the asset (only applied for projects). If project has no template it should state 'self' as template url",
    )
    dependencies = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        default=None,
        help_text="Automatically calculated based on the package.json, pyproject.toml or alternatives. String like: python=3.10,node=16.0",
    )

    readme_url = models.URLField(
        null=True,
        blank=True,
        default=None,
        help_text="This will be used to synch only lessons from github. Projects, quizzes and exercises it will try README.md for english and README.lang.md for other langs",
    )
    intro_video_url = models.URLField(null=True, blank=True, default=None)
    solution_video_url = models.URLField(null=True, blank=True, default=None)
    readme = models.TextField(null=True, blank=True, default=None)
    readme_raw = models.TextField(null=True, blank=True, default=None)
    readme_updated_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)

    html = models.TextField(null=True, blank=True, default=None)

    solution_readme = models.TextField(null=True, blank=True, default=None)

    academy = models.ForeignKey(Academy, on_delete=models.SET_NULL, null=True, default=None, blank=True)

    config = models.JSONField(null=True, blank=True, default=None)
    manifest = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="LearnPack Cloud published manifest snapshot (lessons, titles, etc.)",
    )

    external = models.BooleanField(
        default=False,
        help_text="External assets will open in a new window, they are not built using breathecode or learnpack tecnology",
        db_index=True,
    )

    enable_table_of_content = models.BooleanField(
        default=True, help_text="If true, it shows a tabled on contents on top of the lesson"
    )
    interactive = models.BooleanField(default=False, db_index=True, help_text="If true, it means is learnpack enabled")
    with_solutions = models.BooleanField(default=False, db_index=True)
    feature = models.BooleanField(
        default=False, help_text="If true, it will be shown in the landing pages of the website for marketing purposes"
    )
    with_video = models.BooleanField(default=False, db_index=True)
    graded = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "Legacy asset flag. All assets are graded with AI and telemetry scores are always calculated. "
            "When true, it only controls whether a LearnPack session may update the student task."
        ),
    )
    gitpod = models.BooleanField(
        default=False,
        help_text="If true, it means it can be opened on cloud provisioning vendors like Gitpod or Codespaces",
    )
    agent = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        default=None,
        help_text="If value is vscode, then we recommend to open this exercise/project in vscode and instructions will be different. If it is standalone, then you can open it directly from the terminal",
    )
    duration = models.IntegerField(null=True, blank=True, default=None, help_text="In hours")

    difficulty = models.CharField(max_length=20, choices=DIFFICULTY, default=None, null=True, blank=True)

    # NOT RELATED TO SEO, VISIBILITY IS INTERNAL, other academies won't see it!!!!
    visibility = models.CharField(
        max_length=20,
        choices=VISIBILITY,
        default=PUBLIC,
        help_text="This is an internal property. It won't be shown internally to other academies unless is public",
        db_index=True,
    )
    asset_type = models.CharField(max_length=20, choices=TYPE, db_index=True)

    superseded_by = models.OneToOneField(
        "Asset",
        related_name="previous_version",
        on_delete=models.SET_NULL,
        null=True,
        default=None,
        blank=True,
        help_text="The newer version of the article (null if it is the latest version). This is used for technology deprecation, for example, a new article to explain the new version of react router",
    )

    status = models.CharField(
        max_length=20,
        choices=ASSET_STATUS,
        default=NOT_STARTED,
        help_text="It won't be shown on the website until the status is published",
        db_index=True,
    )

    is_auto_subscribed = models.BooleanField(
        default=True,
        help_text="If auto subscribed, the system will attempt to listen to push event and update the asset meta based on github",
    )
    sync_status = models.CharField(
        max_length=20,
        choices=ASSET_SYNC_STATUS,
        default=None,
        null=True,
        blank=True,
        help_text="Internal state automatically set by the system based on sync",
        db_index=True,
    )
    last_synch_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)
    github_commit_hash = models.CharField(max_length=100, null=True, blank=True, default=None, db_index=True)

    github_activity_log = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "JSON array (max 10 objects, newest first) logging GitHub-related activity: pulls, pushes, "
            "webhooks, scheduled jobs, and academy API actions. Each object includes ``kind`` and "
            "``kind_help_text`` (English). "
            "Written by Celery tasks, academy views, and the GitHub webhook handler. "
            "Update via registry.utils.record_github_activity. API exposes this as ``github_activity_logs`` (array) on asset payloads."
        ),
    )

    test_status = models.CharField(
        max_length=20,
        choices=ASSET_SYNC_STATUS,
        default=None,
        null=True,
        blank=True,
        help_text="Internal state automatically set by the system based on test",
        db_index=True,
    )
    published_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)
    last_test_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)
    status_text = models.TextField(
        null=True, default=None, blank=True, help_text="Used by the sych status to provide feedback"
    )

    authors_username = models.CharField(
        max_length=80,
        null=True,
        default=None,
        blank=True,
        help_text="Github usernames separated by comma",
        db_index=True,
    )
    assessment = models.ForeignKey(
        Assessment,
        on_delete=models.SET_NULL,
        default=None,
        blank=True,
        null=True,
        help_text="Connection with the assessment breathecode app",
    )
    author = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        default=None,
        blank=True,
        null=True,
        help_text="Who wrote the lesson, not necessarily the owner",
    )
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name="owned_lessons",
        default=None,
        blank=True,
        null=True,
        help_text="The owner has the github premissions to update the lesson",
    )

    is_seo_tracked = models.BooleanField(default=False, db_index=True)
    seo_keywords = models.ManyToManyField(
        AssetKeyword, blank=True, help_text="Optimize for a max of two keywords per asset"
    )

    optimization_rating = models.FloatField(
        null=True, blank=True, default=None, help_text="Automatically filled (1 to 100)"
    )
    last_seo_scan_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)
    seo_json_status = models.JSONField(null=True, blank=True, default=None)

    telemetry_stats = models.JSONField(
        null=True, blank=True, default=None, help_text="Daily stats about the telemetry of the asset"
    )

    # clean status refers to the cleaning of the readme file

    last_cleaning_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)
    cleaning_status_details = models.TextField(null=True, blank=True, default=None)
    cleaning_status = models.CharField(
        max_length=20,
        choices=ASSET_SYNC_STATUS,
        default="PENDING",
        null=True,
        blank=True,
        help_text="Internal state automatically set by the system based on cleanup",
        db_index=True,
    )

    delivery_instructions = models.TextField(
        null=True, default=None, blank=True, help_text="Tell students how to deliver this project"
    )
    delivery_formats = models.CharField(
        max_length=255,
        default="url",
        help_text="Comma separated list of supported formats. Eg: url, image/png, application/pdf",
    )
    delivery_regex_url = models.CharField(
        max_length=255,
        default=None,
        blank=True,
        null=True,
        help_text='Will only be used if "url" is the delivery format',
    )

    assets_related = models.ManyToManyField(
        "self",
        blank=True,
        symmetrical=False,
        help_text="Related assets used to get prepared before going through this asset.",
    )

    flag_seed = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        editable=False,
        help_text="Auto-generated seed for CTF and other delivery flags, this is used by the assignment app to validate the flags automatically",
    )

    allow_contributions = models.BooleanField(
        default=True,
        help_text="Indicates if the repo of the asset is public or private. if its public, it will be set as True, otherwise it will be set as False",
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self):
        return f"{self.slug}"

    def build_ai_context(self):
        try:
            lang = self.lang or (self.category.lang if self.category else None)
            lang_name = LANG_MAP.get(lang, lang) if lang else "unknown"

            context = f"This {self.asset_type} about {self.title} is written in {lang_name}. "

            translations = ", ".join([x.title for x in self.all_translations.all()])
            if translations:
                context = context[:-2]
                context += f", and it has the following language translations: {translations}. "

            if self.solution_url:
                context = context[:-2]
                context += f", and it has a solution code this link is: {self.solution_url}. "

            if self.solution_video_url:
                context = context[:-2]
                context += f", and it has a video solution this link is {self.solution_video_url}. "

            if self.category:
                context += f"Its category related is (what type of skills the student will get) {self.category.title}. "

            technologies = ", ".join([x.title for x in self.technologies.filter(Q(lang=lang) | Q(lang=None))])
            if technologies:
                context += f"This asset is about the following technologies: {technologies}. "

            if self.external:
                context += "This asset is external, which means it opens outside 4geeks. "

            if self.interactive:
                context += "This asset opens as a LearnPack Package so it has a step-by-step of the exercises that you should follow. "

            if self.gitpod:
                context += (
                    f"This {self.asset_type} can be opened both locally or with click and code (This "
                    "way you don't have to install anything and it will open automatically on gitpod or github codespaces). "
                )

            if self.interactive == True and self.with_video == True:
                context += f"This {self.asset_type} has videos on each step. "

            if self.interactive == True and self.with_solutions == True:
                context += f"This {self.asset_type} has a code solution on each step. "

            if self.duration:
                context += f"This {self.asset_type} will last {self.duration} hours. "

            if self.difficulty:
                context += f"Its difficulty is considered as {self.difficulty}. "

            if self.superseded_by and self.superseded_by.title != self.title:
                context += f"This {self.asset_type} has a previous version which is: {self.superseded_by.title}. "

            if self.asset_type == "PROJECT" and not self.delivery_instructions:
                context += "This project should be delivered by sending a github repository URL. "

            if self.asset_type == "PROJECT" and self.delivery_instructions and self.delivery_formats:
                context += f"This project should be delivered by adding a file of one of these types: {self.delivery_formats}. "

            if self.asset_type == "PROJECT" and self.delivery_regex_url:
                context += (
                    f"This project should be delivered with a URL that follows this format: {self.delivery_regex_url}. "
                )

            assets_related = ", ".join([x.slug for x in self.assets_related.all()])
            if assets_related:
                context += (
                    f"In case you still need to learn more about the basics of this {self.asset_type}, "
                    "you can check these lessons, and exercises, "
                    f"and related projects to get ready for this content: {assets_related}. "
                )

            if self.html:
                context += "The markdown file with "

                if self.asset_type == "PROJECT":
                    context += "the instructions"
                else:
                    context += "the content"

                context += f" of this {self.asset_type} is the following: {self.html}."

            if self.solution_readme:
                context += (
                    "\n\n"
                    "the following steps are the solution we propose for students to follow to complete the project, "
                    "when asked you can use this information to help students but don't provide whole solution as a whole, you can share a small part of the solution but only if the student clearly demonstrates in the conversation that they have tried to solve the problem themselves, "
                    "do not give away passwords that the student must break or find by itself, "
                    "use lots of hints on how to approach the problem and you can also mention tools that can be used to approach the problems: "
                    "\n\n"
                    f"{self.solution_readme}."
                )

            return context
        except Exception as e:
            # Return a basic context if there's an error
            return f"This {self.asset_type} about {self.title} has an error building context: {str(e)}"

    def save(self, *args, **kwargs):

        slug_modified = False
        title_modified = False
        readme_modified = False
        status_modified = False

        if self.asset_type == "PROJECT" and not self.flag_seed:
            self.flag_seed = uuid.uuid4().hex[:16]

        if self.__old_readme_raw != self.readme_raw:
            readme_modified = True
            self.readme_updated_at = timezone.now()
            self.cleaning_status = "PENDING"

        if self.__old_title != self.title:
            title_modified = True

        if self.__old_status != self.status:
            status_modified = True

        # only validate this on creation
        if self.pk is None or self.__old_slug != self.slug:
            slug_modified = True
            alias = AssetAlias.objects.filter(slug=self.slug).first()
            if alias is not None:
                raise Exception(
                    f"New slug {self.slug} for {self.__old_slug} is already taken by alias for asset {alias.asset.slug}"
                )
        self.full_clean()

        super().save(*args, **kwargs)
        _d = self.__dict__
        self.__old_slug = _d.get("slug")
        self.__old_readme_raw = _d.get("readme_raw")
        self.__old_status = _d.get("status")
        self.__old_title = _d.get("title")

        if slug_modified:
            asset_slug_modified.send_robust(instance=self, sender=Asset)
        if readme_modified:
            asset_readme_modified.send_robust(instance=self, sender=Asset)
        if title_modified:
            asset_title_modified.send_robust(instance=self, sender=Asset)
        if status_modified:
            asset_status_updated.send_robust(instance=self, sender=Asset)

        # Send asset_saved signal synchronously to avoid transaction issues
        asset_saved.send_robust(instance=self, sender=Asset)

    def get_preview_generation_url(self):

        if self.category is not None:
            return self.category.preview_generation_url

        return None

    def get_repo_meta(self):
        # def get_url_info(url: str):
        url = self.readme_url
        result = re.search(r"blob\/([\w\-]+)", url)
        branch_name = None
        if result is not None:
            branch_name = result.group(1)

        result = re.search(r"https?:\/\/github\.com\/([\w\-]+)\/([\w\-]+)\/?", url)
        if result is None:
            raise Exception("Invalid URL when looking organization: " + url)

        org_name = result.group(1)
        repo_name = result.group(2)

        return org_name, repo_name, branch_name

    def apply_learn_config(self, config):
        """
        Apply a parsed learn.json config to this asset (PROJECT/EXERCISE).
        Updates title, description, preview, video, duration, template_url, difficulty,
        solution, delivery, technologies, gitpod, etc. Saves and returns self.
        """
        if not config:
            raise Exception("No configuration json found")

        if self.asset_type in ["QUIZ"]:
            raise Exception("Can only process exercise and project config objects")

        from breathecode.registry.actions import get_video_url

        if "title" in config:
            if isinstance(config["title"], str):
                if self.lang in ["", "us", "en"] or self.title == "" or self.title is None:
                    self.title = config["title"]
            elif isinstance(config["title"], dict) and self.lang:
                if self.lang in ["us", "en"]:
                    self.title = config["title"].get("en") or config["title"].get("us")
                elif self.lang in config["title"]:
                    self.title = config["title"][self.lang]

        if "description" in config:
            if isinstance(config["description"], str):
                if self.lang in ["", "us", "en"] or self.description == "" or self.description is None:
                    self.description = config["description"]
            elif isinstance(config["description"], dict) and self.lang:
                if self.lang in ["us", "en"]:
                    self.description = config["description"].get("en") or config["description"].get("us")
                elif self.lang in config["description"]:
                    self.description = config["description"][self.lang]

        if "preview" in config:
            self.preview = config["preview"]
        else:
            message = (
                "Missing preview URL, you can specify a 'preview' property in the learn.json file "
                "that points to a remote image url like https://example.com/image.png"
            )
            self.log_error(AssetErrorLogType.MISSING_PREVIEW, status_text=message)
            self.sync_status = "ERROR"
            self.status_text = message

        if "video-id" in config:
            self.solution_video_url = get_video_url(str(config["video-id"]))
            self.with_video = True

        if "video" in config and isinstance(config["video"], dict):
            if "intro" in config["video"] and config["video"]["intro"] is not None:
                if isinstance(config["video"]["intro"], str):
                    self.intro_video_url = get_video_url(str(config["video"]["intro"]))
                else:
                    if "en" in config["video"]["intro"]:
                        config["video"]["intro"]["us"] = config["video"]["intro"]["en"]
                    elif "us" in config["video"]["intro"]:
                        config["video"]["intro"]["en"] = config["video"]["intro"]["us"]
                    if self.lang in config["video"]["intro"]:
                        self.intro_video_url = get_video_url(str(config["video"]["intro"][self.lang]))

            if "solution" in config["video"] and config["video"]["solution"] is not None:
                if isinstance(config["video"]["solution"], str):
                    self.solution_video_url = get_video_url(str(config["video"]["solution"]))
                    self.with_video = True
                    self.with_solutions = True
                else:
                    if "en" in config["video"]["solution"]:
                        config["video"]["solution"]["us"] = config["video"]["solution"]["en"]
                    elif "us" in config["video"]["solution"]:
                        config["video"]["solution"]["en"] = config["video"]["solution"]["us"]
                    if self.lang in config["video"]["solution"]:
                        self.with_solutions = True
                        self.solution_video_url = get_video_url(str(config["video"]["solution"][self.lang]))
                        self.with_video = True

        if "duration" in config:
            self.duration = config["duration"]

        if "template_url" in config:
            if self.asset_type != "PROJECT":
                self.log_error("template-url", "Only asset types projects can have templates")
            else:
                self.template_url = config["template_url"]
        else:
            self.template_url = None

        if "difficulty" in config:
            self.difficulty = config["difficulty"].upper()
        if "videoSolutions" in config:
            self.with_solutions = True
            self.with_video = True

        if "editor" in config and "agent" in config["editor"]:
            self.agent = config["editor"]["agent"]

        if "solution" in config:
            self.with_solutions = True
            if isinstance(config["solution"], str):
                self.solution_url = config["solution"]
            elif isinstance(config["solution"], dict):
                if self.lang in ["us", "en"]:
                    if "us" in config["solution"]:
                        self.solution_url = config["solution"]["us"]
                    if "en" in config["solution"]:
                        self.solution_url = config["solution"]["en"]
                elif self.lang in config["solution"]:
                    self.solution_url = config["solution"][self.lang]

        if "grading" not in config and ("projectType" not in config or config["projectType"] != "tutorial"):
            self.interactive = False
        elif "projectType" in config and config["projectType"] == "tutorial":
            self.gitpod = "localhostOnly" not in config or not config["localhostOnly"]
            self.interactive = True
        elif "grading" in config and config["grading"] in ["isolated", "incremental"]:
            self.gitpod = "localhostOnly" not in config or not config["localhostOnly"]
            self.interactive = True

        if "technologies" in config:
            self.technologies.clear()
            for tech_slug in config["technologies"]:
                technology = AssetTechnology.get_or_create(tech_slug)
                if technology.lang is not None and technology.lang != "":
                    if technology.lang in ["us", "en"] and self.lang not in ["us", "en"]:
                        continue
                    if technology.lang != self.lang:
                        continue
                self.technologies.add(technology)

        if "delivery" in config:
            if "instructions" in config["delivery"]:
                if isinstance(config["delivery"]["instructions"], str):
                    self.delivery_instructions = config["delivery"]["instructions"]
                elif (
                    isinstance(config["delivery"]["instructions"], dict)
                    and self.lang in config["delivery"]["instructions"]
                ):
                    self.delivery_instructions = config["delivery"]["instructions"][self.lang]

            if "formats" in config["delivery"]:
                if isinstance(config["delivery"]["formats"], list):
                    self.delivery_formats = ",".join(config["delivery"]["formats"])
                elif isinstance(config["delivery"]["formats"], str):
                    self.delivery_formats = config["delivery"]["formats"]

            if "url" in (self.delivery_formats or ""):
                if "regex" in config["delivery"] and isinstance(config["delivery"]["regex"], str):
                    self.delivery_regex_url = config["delivery"]["regex"].replace("\\\\", "\\")
        else:
            self.delivery_instructions = ""
            self.delivery_formats = "url"
            self.delivery_regex_url = ""

        if "gitpod" in config:
            if config["gitpod"] in ["True", "true", "1", True]:
                self.gitpod = True
            elif config["gitpod"] in ["False", "false", "0", False]:
                self.gitpod = False

        self.save()

        from breathecode.registry.actions import set_asset_skills

        set_asset_skills(self, config.get("skills"))
        return self

    def to_learn_config(self):
        """
        Build the full learn.json dict from this asset (and its translations).
        Used when pushing PROJECT/EXERCISE to GitHub so one mapping drives push and pull.
        """
        translations = list(self.all_translations.all())
        if self not in translations:
            translations = [self] + translations
        else:
            translations = [self] + [t for t in translations if t != self]

        title = {}
        description = {}
        solution = {}
        video_intro = {}
        video_solution = {}
        delivery_instructions = {}

        for t in translations:
            lang = t.lang or "us"
            if lang in ["", "en"]:
                lang = "us"
            if t.title:
                title[lang] = t.title
            if t.description:
                description[lang] = t.description
            if t.solution_url:
                solution[lang] = t.solution_url
            if t.intro_video_url:
                video_intro[lang] = t.intro_video_url
            if t.solution_video_url:
                video_solution[lang] = t.solution_video_url
            if t.delivery_instructions:
                delivery_instructions[lang] = t.delivery_instructions

        config = {
            "slug": self.slug,
            "title": title if len(title) > 1 else (list(title.values())[0] if title else self.title or ""),
            "description": (
                description
                if len(description) > 1
                else (list(description.values())[0] if description else self.description or "")
            ),
            "preview": self.preview or "",
            "difficulty": (self.difficulty or "").upper() if self.difficulty else None,
            "duration": self.duration,
            "template_url": self.template_url,
            "gitpod": self.gitpod,
            "technologies": [t.slug for t in self.technologies.all()],
            "projectType": self.asset_type.lower() if self.asset_type in ["PROJECT", "EXERCISE"] else "exercise",
        }

        # the learn.json is the source of truth of the skills, keep its raw value (copied below) when it exists
        if self.skills_source == SKILLS_SOURCE_FILE and not (self.config and "skills" in self.config):
            config["skills"] = [x.skill.slug for x in self.asset_skills.select_related("skill").order_by("id")]

        if solution:
            config["solution"] = solution if len(solution) > 1 else list(solution.values())[0]
        if video_intro or video_solution:
            config["video"] = {}
            if video_intro:
                config["video"]["intro"] = video_intro if len(video_intro) > 1 else list(video_intro.values())[0]
            if video_solution:
                config["video"]["solution"] = (
                    video_solution if len(video_solution) > 1 else list(video_solution.values())[0]
                )
        if self.agent:
            config["editor"] = {"agent": self.agent}
        if self.interactive:
            config["grading"] = "incremental"
            config["projectType"] = "tutorial"
            config["localhostOnly"] = not self.gitpod
        if delivery_instructions or self.delivery_formats or self.delivery_regex_url:
            config["delivery"] = {
                "instructions": (
                    delivery_instructions
                    if len(delivery_instructions) > 1
                    else (
                        list(delivery_instructions.values())[0]
                        if delivery_instructions
                        else self.delivery_instructions or ""
                    )
                ),
                "formats": [f.strip() for f in (self.delivery_formats or "url").split(",")],
                "regex": (self.delivery_regex_url or "").replace("\\", "\\\\"),
            }

        if self.config:
            for key in [
                "slug",
                "title",
                "description",
                "preview",
                "difficulty",
                "duration",
                "template_url",
                "gitpod",
                "technologies",
                "skills",
                "projectType",
                "solution",
                "video",
                "editor",
                "grading",
                "localhostOnly",
                "delivery",
            ]:
                if key not in config and key in self.config:
                    config[key] = self.config[key]

        return config

    @classmethod
    def learn_config_to_metadata(cls, config, lang=None):
        """
        Extract flat metadata dict from learn.json for import flow.
        Returns asset_type, title, description, difficulty, duration, technologies, slug, preview.
        """
        metadata = {}
        if "projectType" in config:
            pt = config["projectType"]
            if pt == "project":
                metadata["asset_type"] = "PROJECT"
            elif pt == "exercise":
                metadata["asset_type"] = "EXERCISE"
        if "title" in config:
            if isinstance(config["title"], str):
                metadata["title"] = config["title"]
            elif isinstance(config["title"], dict):
                preferred = lang or "us"
                if preferred in config["title"]:
                    metadata["title"] = config["title"][preferred]
                else:
                    metadata["title"] = config["title"].get("en") or config["title"].get("us")
        if "description" in config:
            if isinstance(config["description"], str):
                metadata["description"] = config["description"]
            elif isinstance(config["description"], dict):
                preferred = lang or "us"
                if preferred in config["description"]:
                    metadata["description"] = config["description"][preferred]
                else:
                    metadata["description"] = config["description"].get("en") or config["description"].get("us")
        if "difficulty" in config:
            metadata["difficulty"] = config["difficulty"]
        if "duration" in config:
            metadata["duration"] = config["duration"]
        if "technologies" in config:
            metadata["technologies"] = config["technologies"]
        if "skills" in config:
            metadata["skills"] = config["skills"]
        if "slug" in config:
            metadata["slug"] = config["slug"]
        if "preview" in config:
            metadata["preview"] = config["preview"]
        return metadata

    @classmethod
    def sync_fields_to_learn_config(cls, asset, updated_fields):
        """
        Given an asset and a dict of updated fields (from serializer), return updated learn.json.
        Patches asset.config with the updated fields using the same mapping as to_learn_config.
        """
        if not asset.config:
            return None

        config = asset.config.copy()

        if "solution_url" in updated_fields:
            solution_url = updated_fields["solution_url"]
            if solution_url is None:
                if "solution" in config:
                    if isinstance(config["solution"], dict):
                        if asset.lang in config["solution"]:
                            del config["solution"][asset.lang]
                    else:
                        del config["solution"]
            else:
                if "solution" not in config:
                    config["solution"] = {}
                if isinstance(config["solution"], str):
                    config["solution"] = {"en": config["solution"]}
                if asset.lang in ["us", "en"]:
                    config["solution"]["us"] = solution_url
                    config["solution"]["en"] = solution_url
                else:
                    config["solution"][asset.lang] = solution_url

        if "preview" in updated_fields:
            config["preview"] = updated_fields["preview"]

        if "title" in updated_fields:
            title = updated_fields["title"]
            if "title" not in config:
                config["title"] = {}
            if isinstance(config["title"], str):
                config["title"] = {"en": config["title"]}
            if asset.lang in ["us", "en"]:
                config["title"]["us"] = title
                config["title"]["en"] = title
            else:
                config["title"][asset.lang] = title

        if "description" in updated_fields:
            description = updated_fields["description"]
            if "description" not in config:
                config["description"] = {}
            if isinstance(config["description"], str):
                config["description"] = {"en": config["description"]}
            if asset.lang in ["us", "en"]:
                config["description"]["us"] = description
                config["description"]["en"] = description
            else:
                config["description"][asset.lang] = description

        if "template_url" in updated_fields:
            config["template_url"] = updated_fields["template_url"]

        if "difficulty" in updated_fields:
            difficulty = updated_fields["difficulty"]
            config["difficulty"] = difficulty.upper() if (difficulty and isinstance(difficulty, str)) else difficulty

        if "duration" in updated_fields:
            config["duration"] = updated_fields["duration"]

        if "gitpod" in updated_fields:
            config["gitpod"] = updated_fields["gitpod"]

        if "agent" in updated_fields:
            if "editor" not in config:
                config["editor"] = {}
            config["editor"]["agent"] = updated_fields["agent"]

        if "solution_video_url" in updated_fields:
            solution_video_url = updated_fields["solution_video_url"]
            if "video" not in config:
                config["video"] = {}
            if solution_video_url is None:
                if "solution" in config["video"]:
                    if isinstance(config["video"]["solution"], dict) and asset.lang in config["video"]["solution"]:
                        del config["video"]["solution"][asset.lang]
                    else:
                        del config["video"]["solution"]
            else:
                if "solution" not in config["video"]:
                    config["video"]["solution"] = {}
                if isinstance(config["video"]["solution"], str):
                    config["video"]["solution"] = {"en": config["video"]["solution"]}
                if asset.lang in ["us", "en"]:
                    config["video"]["solution"]["us"] = solution_video_url
                    config["video"]["solution"]["en"] = solution_video_url
                else:
                    config["video"]["solution"][asset.lang] = solution_video_url

        if "intro_video_url" in updated_fields:
            intro_video_url = updated_fields["intro_video_url"]
            if "video" not in config:
                config["video"] = {}
            if intro_video_url is None:
                if "intro" in config["video"]:
                    if isinstance(config["video"]["intro"], dict) and asset.lang in config["video"]["intro"]:
                        del config["video"]["intro"][asset.lang]
                    else:
                        del config["video"]["intro"]
            else:
                if "intro" not in config["video"]:
                    config["video"]["intro"] = {}
                if isinstance(config["video"]["intro"], str):
                    config["video"]["intro"] = {"en": config["video"]["intro"]}
                if asset.lang in ["us", "en"]:
                    config["video"]["intro"]["us"] = intro_video_url
                    config["video"]["intro"]["en"] = intro_video_url
                else:
                    config["video"]["intro"][asset.lang] = intro_video_url

        if "delivery_instructions" in updated_fields:
            if "delivery" not in config:
                config["delivery"] = {}
            instructions = updated_fields["delivery_instructions"]
            if instructions is None:
                if "instructions" in config["delivery"]:
                    if (
                        isinstance(config["delivery"]["instructions"], dict)
                        and asset.lang in config["delivery"]["instructions"]
                    ):
                        del config["delivery"]["instructions"][asset.lang]
                    else:
                        del config["delivery"]["instructions"]
            else:
                if "instructions" not in config["delivery"]:
                    config["delivery"]["instructions"] = {}
                if isinstance(config["delivery"]["instructions"], str):
                    config["delivery"]["instructions"] = {"en": config["delivery"]["instructions"]}
                if asset.lang in ["us", "en"]:
                    config["delivery"]["instructions"]["us"] = instructions
                    config["delivery"]["instructions"]["en"] = instructions
                else:
                    config["delivery"]["instructions"][asset.lang] = instructions

        if "delivery_formats" in updated_fields:
            if "delivery" not in config:
                config["delivery"] = {}
            formats = updated_fields["delivery_formats"]
            if formats:
                config["delivery"]["formats"] = (
                    [f.strip() for f in formats.split(",")] if isinstance(formats, str) else formats
                )
            else:
                config["delivery"]["formats"] = []

        if "delivery_regex_url" in updated_fields:
            if "delivery" not in config:
                config["delivery"] = {}
            regex = updated_fields["delivery_regex_url"]
            config["delivery"]["regex"] = regex.replace("\\", "\\\\") if regex else ""

        if "technologies" in updated_fields:
            technologies = updated_fields["technologies"]
            if technologies and isinstance(technologies, list) and len(technologies) > 0:
                config["technologies"] = (
                    [t.slug for t in technologies] if hasattr(technologies[0], "slug") else technologies
                )
            else:
                config["technologies"] = []

        return config

    @property
    def is_in_subdirectory(self):
        """
        True when this asset's readme_url points to a file inside a repo subdirectory
        (e.g. .../blob/main/projects/myproject/README.md). When True for a PROJECT,
        do not use asset.url as "clone and start"; use template_url or treat as read-only.
        """
        return bool(get_base_path_from_readme_url(self.readme_url))

    def get_readme(self, parse=None, remove_frontmatter=False, silent=True):

        if self.readme is None:
            self.readme = self.readme_raw

        if self.readme is None or self.readme == "":
            if self.asset_type != "QUIZ":
                if not silent:
                    raise Exception("Readme file was not found")

                AssetErrorLog.log_once(
                    slug=AssetErrorLogType.EMPTY_README,
                    path=self.slug,
                    asset_type=self.asset_type,
                    asset=self,
                    status_text="Readme file was not found",
                )
            self.set_readme(
                get_template("empty.md").render(
                    {
                        "title": self.title,
                        "lang": self.lang,
                        "asset_type": self.asset_type,
                    }
                )
            )

        if self.readme_url is None and self.asset_type == "LESSON":
            self.readme_url = self.url
            # Use update() instead of save() to avoid recursive signal triggering
            Asset.objects.filter(id=self.id).update(readme_url=self.url)

        readme = {
            "clean": self.readme,
            "decoded": Asset.decode(self.readme),
            "raw": self.readme_raw,
            "decoded_raw": Asset.decode(self.readme_raw),
        }

        if parse:
            # external assets will have a default markdown readme generated internally
            extension = ".md"
            if self.readme_url and self.readme_url != "":
                u = urlparse(self.readme_url)
                extension = pathlib.Path(u[2]).suffix if not self.external else ".md"

            if extension in [".md", ".mdx", ".txt"]:
                readme = self.parse(readme, format="markdown", remove_frontmatter=remove_frontmatter)
            elif extension in [".ipynb"]:
                readme = self.parse(readme, format="notebook")
            else:
                if not silent:
                    raise Exception(f"Invalid Readme URL with extension: {extension if extension else 'no extension'}")

                AssetErrorLog.log_once(
                    slug=AssetErrorLogType.INVALID_README_URL,
                    path=self.slug,
                    asset_type=self.asset_type,
                    asset=self,
                    status_text=f"Invalid Readme URL with extension {extension}",
                )
        return readme

    def parse(self, readme, format="markdown", remove_frontmatter=False):
        if format == "markdown":
            _data = frontmatter.loads(readme["decoded"])
            readme["frontmatter"] = _data.metadata
            readme["frontmatter"]["format"] = format
            readme["decoded"] = _data.content
            readme["html"] = markdown.markdown(_data.content, extensions=["markdown.extensions.fenced_code"])
        if format == "notebook":
            import nbformat
            from nbconvert import HTMLExporter

            notebook = nbformat.reads(readme["decoded"], as_version=4)
            # Instantiate the exporter. We use the `classic` template for now; we'll get into more details
            # later about how to customize the exporter further. You can use 'basic'
            html_exporter = HTMLExporter(template_name="basic")
            # Process the notebook we loaded earlier
            body, resources = html_exporter.from_notebook_node(notebook)
            readme["frontmatter"] = resources
            readme["frontmatter"]["format"] = format
            readme["html"] = body
        return readme

    def get_thumbnail_name(self):

        slug1 = self.category.slug if self.category is not None else "default"
        slug2 = self.slug

        if self.academy is None:
            raise Exception("Asset needs to belong to an academy to generate its thumbnail")

        return f"{self.academy.slug}-{slug1}-{slug2}.png"

    @staticmethod
    def encode(content):
        if content is not None:
            return str(base64.b64encode(content.encode("utf-8")).decode("utf-8"))
        return None

    @staticmethod
    def decode(content):
        if content is not None:
            return base64.b64decode(content.encode("utf-8")).decode("utf-8")
        return None

    def set_readme(self, content):
        self.readme = Asset.encode(content)
        return self

    def log_error(self, error_slug, status_text=None):
        return AssetErrorLog.log_once(
            slug=error_slug,
            path=self.slug,
            asset=self,
            asset_type=self.asset_type,
            status_text=status_text,
        )

    def generate_quiz_json(self):

        if not self.assessment:
            return None

        config = self.assessment.to_json()
        config["info"]["description"] = self.description
        config["lang"] = self.lang
        config["technologies"] = [t.slug for t in self.technologies.all()]

        # keep the skills declared in the quiz json, it is their source of truth
        previous_info = self.config.get("info") if isinstance(self.config, dict) else None
        if isinstance(previous_info, dict) and "skills" in previous_info:
            config["info"]["skills"] = previous_info["skills"]
        elif self.skills_source == SKILLS_SOURCE_FILE:
            config["info"]["skills"] = [x.skill.slug for x in self.asset_skills.select_related("skill").order_by("id")]

        return config

    def get_tasks(self):

        if self.readme is None:
            return []

        regex = r"\-\s\[(?P<status>[\sxX-])\]\s(?P<label>.+)"
        findings = list(re.finditer(regex, self.get_readme()["decoded"]))
        tasks = []
        while len(findings) > 0:
            task_find = findings.pop(0)
            task = task_find.groupdict()
            task["id"] = hashlib.md5(task["label"].encode("utf-8")).hexdigest()
            task["status"] = "DONE" if "status" in task and task["status"].strip().lower() == "x" else "PENDING"

            tasks.append(task)
        return tasks

    def get_canonical_translation_asset(self):
        """
        Return the canonical asset among this asset and its translations.

        Canonical rule is language-agnostic and deterministic: pick the asset with the
        smallest id in the translation group.
        """
        candidates = [self]
        candidates.extend(list(self.all_translations.all()))

        # Keep unique ids only to avoid duplicated self-references in all_translations.
        unique_candidates = {}
        for candidate in candidates:
            if candidate and candidate.id is not None:
                unique_candidates[candidate.id] = candidate

        if not unique_candidates:
            return self

        canonical_id = min(unique_candidates.keys())
        return unique_candidates[canonical_id]

    @staticmethod
    def get_by_slug(asset_slug, request=None, asset_type=None):
        is_alias = True
        user = None
        if request is not None and not isinstance(request.user, AnonymousUser):
            user = request.user

        alias = AssetAlias.objects.filter(Q(slug=asset_slug) | Q(asset__slug=asset_slug)).first()
        if not alias:
            alias = Asset.objects.filter(slug=asset_slug).first()
            is_alias = False

        if alias is None:
            AssetErrorLog.log_once(
                slug=AssetErrorLogType.SLUG_NOT_FOUND, path=asset_slug, asset_type=asset_type, user=user
            )
            return None
        elif asset_type is not None and alias.asset.asset_type.lower() == asset_type.lower():
            AssetErrorLog.log_once(
                slug=AssetErrorLogType.DIFFERENT_TYPE,
                path=asset_slug,
                asset=alias.asset,
                asset_type=asset_type,
                user=user,
            )

        elif is_alias:
            return alias.asset

        else:
            return alias

    @staticmethod
    def get_by_github_url(github_url):
        """
        Retrieve an Asset object based on a GitHub URL.
        This method parses the provided GitHub URL to extract the organization name,
        repository name, and optionally the branch name. It then searches for an Asset
        object whose `readme_url` contains the relevant GitHub URL components.

        If a branch name is specified, it will return the Asset with the highest version
        number in the branch.

        Args:
            github_url (str): The GitHub URL to parse and search for.
        Returns:
            Asset: The first Asset object that matches the parsed GitHub URL components,
                or None if no matching Asset is found.
        Raises:
            ValueError: If the provided URL is not a valid GitHub URL or does not contain
                        the necessary components.
        """
        parsed_url = urlparse(github_url)
        if parsed_url.netloc != "github.com":
            raise ValueError("Invalid GitHub URL")

        path_parts = parsed_url.path.strip("/").split("/")
        if len(path_parts) < 2:
            raise ValueError("Invalid GitHub URL")

        org_name, repo_name = path_parts[:2]
        branch_name = None

        # if branch is specified in the URL, we will use it to find the asset
        # For example: https://github.com/4GeeksAcademy/react-hello/blob/1.0/README.md
        branch_pattern = "blob" if "blob" in path_parts else "tree" if "tree" in path_parts else None
        if branch_pattern is not None:
            branch_index = path_parts.index(branch_pattern)
            if len(path_parts) > branch_index + 1:
                branch_name = path_parts[branch_index + 1]

        if branch_name:

            def compare_versions(version1, version2):
                v1_parts = list(map(int, version1.split(".")))
                v2_parts = list(map(int, version2.split(".")))

                # Compare each part of the version
                for v1, v2 in zip(v1_parts, v2_parts):
                    if v1 > v2:
                        return 1
                    elif v1 < v2:
                        return -1

                # If all parts are equal, compare lengths
                if len(v1_parts) > len(v2_parts):
                    return 1
                elif len(v1_parts) < len(v2_parts):
                    return -1

                return 0

            pattern = r"^v\d+\.\d+$"
            if not bool(re.match(pattern, branch_name)):
                raise ValueError("Version name must follow the format vX.X, for example: v1.0")

            original_version = branch_name.replace("v", "")
            original_major_version = int(original_version.split(".")[0])

            assets = Asset.objects.filter(readme_url__icontains=f"github.com/{org_name}/{repo_name}/blob/")

            # Extract and compare versions to find the highest one
            highest_version = None
            highest_asset = None
            version_pattern = re.compile(r"/blob/(\d+(\.\d+)*)/README.md")

            for asset in assets:
                match = version_pattern.search(asset.readme_url or "")
                if match:
                    version = match.group(1)
                    major_version = int(version.split(".")[0])
                    if major_version == original_major_version:
                        if highest_version is None or compare_versions(version, highest_version) > 0:
                            highest_version = version
                            highest_asset = asset

            return highest_asset
        else:
            asset = Asset.objects.filter(readme_url__icontains=f"github.com/{org_name}/{repo_name}").first()
        return asset


PENDING = "PENDING"
PROCESSING = "PROCESSING"
DONE = "DONE"
ERROR = "ERROR"
ASSETCONTEXT_STATUS = (
    (PENDING, "PENDING"),
    (PROCESSING, "PROCESSING"),
    (DONE, "DONE"),
    (ERROR, "ERROR"),
)


class AssetContext(models.Model):
    asset = models.OneToOneField(Asset, on_delete=models.CASCADE)
    ai_context = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=ASSETCONTEXT_STATUS,
        default=PENDING,
        help_text="If pending, it means it hasn't been generated yet, processing means that is being generated at this moment, done means it has been generated",
        db_index=True,
    )
    status_text = models.TextField(
        null=True,
        blank=True,
        default=None,
        help_text="Status details, it may be set automatically if enough error information",
    )


class AssetAlias(models.Model):
    slug = models.SlugField(max_length=200, primary_key=True)
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    def __str__(self):
        return self.slug


class AssetSkill(models.Model):
    """Skill that an asset teaches, synced from the asset source file."""

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="asset_skills")
    skill = models.ForeignKey(
        "talent_development.Skill",
        on_delete=models.PROTECT,
        related_name="asset_skills",
        help_text="Remove the skill from every asset source file before deleting it",
    )
    level = models.CharField(
        max_length=15,
        choices=StageCompetency.RequiredLevel.choices,
        null=True,
        blank=True,
        default=None,
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["asset", "skill"], name="uq_asset_skill"),
        ]

    def __str__(self):
        return f"{self.asset_id} • {self.skill_id}"


class AssetComment(models.Model):

    text = models.TextField()
    resolved = models.BooleanField(default=False)
    delivered = models.BooleanField(default=False)
    urgent = models.BooleanField(default=False)
    priority = models.SmallIntegerField(default=False)
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)
    author = models.ForeignKey(
        User, on_delete=models.SET_NULL, default=None, blank=True, null=True, help_text="Who wrote the comment or issue"
    )
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        default=None,
        blank=True,
        null=True,
        related_name="assigned_comments",
        help_text="In charge of resolving the comment or issue",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    def __str__(self):
        return "AssetComment " + str(self.id)


ERROR = "ERROR"
FIXED = "FIXED"
IGNORED = "IGNORED"
ERROR_STATUS = (
    (ERROR, "Error"),
    (FIXED, "Fixed"),
    (IGNORED, "Ignored"),
)


class AssetErrorLog(models.Model):

    asset_type = models.CharField(max_length=20, choices=TYPE, default=None, null=True, blank=True)
    slug = models.SlugField(max_length=200)
    priority = models.SmallIntegerField(default=False)
    status = models.CharField(max_length=20, choices=ERROR_STATUS, default=ERROR)
    path = models.CharField(max_length=200)
    status_text = models.TextField(
        null=True,
        blank=True,
        default=None,
        help_text="Status details, it may be set automatically if enough error information",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        default=None,
        null=True,
        help_text="The user how asked for the asset and got the error",
    )
    asset = models.ForeignKey(
        Asset,
        on_delete=models.SET_NULL,
        default=None,
        null=True,
        help_text='Assign an asset to this error and you will be able to create an alias for it from the django admin bulk actions "create alias"',
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["slug", "asset_type", "path", "asset"],
                condition=Q(asset__isnull=False),
                name="uniq_asset_error_log_with_asset",
            ),
            models.UniqueConstraint(
                fields=["slug", "asset_type", "path"],
                condition=Q(asset__isnull=True),
                name="uniq_asset_error_log_without_asset",
            ),
        ]

    @classmethod
    def log_once(cls, *, slug, path, asset=None, asset_type=None, user=None, status_text=None):
        instance, _ = cls.objects.update_or_create(
            slug=slug,
            asset_type=asset_type,
            path=path,
            asset=asset,
            defaults={
                "status": ERROR,
                "status_text": status_text,
                "user": user,
            },
        )
        return instance

    def __str__(self):
        return f"Error {self.status} with {self.slug}"


class SEOReport(models.Model):

    def __init__(self, *args, **kwargs):
        super(SEOReport, self).__init__(*args, **kwargs)
        self.__shared_state = {}
        self.__log = []

    report_type = models.CharField(max_length=40, help_text="Must be one of the services.seo.action script names")
    status = models.CharField(
        max_length=20,
        choices=ASSET_SYNC_STATUS,
        default="PENDING",
        help_text="Internal state automatically set by the system",
    )
    log = models.JSONField(default=None, null=True, blank=True)
    how_to_fix = models.TextField(default=None, null=True, blank=True)
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)
    rating = models.FloatField(default=None, null=True, blank=True, help_text="Automatically filled (1 to 100)")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    def fatal(self, msg):
        self.__log.append({"rating": -100, "msg": msg})

    def good(self, rating, msg):
        self.__log.append({"rating": rating, "msg": msg})

    def bad(self, rating, msg):
        self.__log.append({"rating": rating, "msg": msg})

    # this data will be shared among all reports as they are
    # being calculated in real time
    def get_state(self):
        return self.__shared_data

    def set_state(self, key, value):
        attrs = ["words"]
        if key in attrs:
            self.__shared_state[key] = value
        else:
            raise Exception(f"Trying to set invalid property {key} on SEO report shared state")

    def get_rating(self):
        total_rating = 100
        for entry in self.__log:
            total_rating += entry["rating"]

        if total_rating < 0:
            return 0
        elif total_rating > 100:
            return 100
        else:
            return total_rating

    def get_log(self):
        return self.__log

    def to_json(self, rating, msg):
        return {"rating": self.get_rating(), "log": self.__log}


class AssetImage(models.Model):
    name = models.CharField(max_length=150)
    mime = models.CharField(max_length=60)
    bucket_url = models.URLField(max_length=255)
    original_url = models.URLField(max_length=255)
    hash = models.CharField(max_length=64)

    assets = models.ManyToManyField(Asset, blank=True, related_name="images")

    last_download_at = models.DateTimeField(null=True, blank=True, default=None)
    download_details = models.TextField(null=True, blank=True, default=None)
    download_status = models.CharField(
        max_length=20,
        choices=ASSET_SYNC_STATUS,
        default="PENDING",
        null=True,
        blank=True,
        help_text="Internal state automatically set by the system based on download",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self):
        return f"{self.name} ({self.id})"


class CredentialsOriginality(models.Model):

    token = models.CharField(max_length=255)
    balance = models.FloatField(default=0)  # balance
    usage = models.JSONField(default=dict)
    last_call_at = models.DateTimeField(default=None, null=True, blank=True)

    academy = models.OneToOneField(Academy, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)


ASSET_ORIGINALITY_STATUS = (
    ("PENDING", "Pending"),
    ("ERROR", "Error"),
    ("COMPLETED", "Completed"),
    ("WARNING", "Warning"),
)


class OriginalityScan(models.Model):

    success = models.BooleanField(null=True, default=None, blank=True)
    score_original = models.FloatField(null=True, default=None, blank=True)
    score_ai = models.FloatField(null=True, default=None, blank=True)
    credits_used = models.IntegerField(default=0)
    content = models.TextField()

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)

    status = models.CharField(
        max_length=20, choices=ASSET_ORIGINALITY_STATUS, default="PENDING", help_text="Scan for originality"
    )
    status_text = models.TextField(default=None, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)


VARIABLE_TYPE = (
    ("MARKDOWN", "Markdown"),
    ("PYTHON_CODE", "Python"),
    ("FETCH_JSON", "Fetch json from url"),
    ("FETCH_TEXT", "Fetch text from url"),
)

CONTENT_VAR_STATUS = (
    ("PENDING", "Pending"),
    ("ERROR", "Error"),
    ("COMPLETED", "Completed"),
)


class ContentVariable(models.Model):

    key = models.CharField(max_length=100)
    value = models.TextField()
    default_value = models.TextField(
        help_text="If the variable type is fetch or code and the processing fails, the default value will be used"
    )

    lang = models.CharField(
        max_length=2, blank=True, default=None, null=True, help_text="Leave blank if will be shown in all languages"
    )

    academy = models.ForeignKey(Academy, on_delete=models.CASCADE)

    var_type = models.CharField(
        max_length=20,
        choices=VARIABLE_TYPE,
        default="MARKDOWN",
        help_text="Code vars accept python code, Fetch vars accept HTTP GET",
    )

    status = models.CharField(
        max_length=20,
        choices=CONTENT_VAR_STATUS,
        default="PENDING",
        help_text="Code vars accept python code, Fetch vars accept HTTP GET",
    )

    status_text = models.TextField(
        null=True,
        default=None,
        blank=True,
        help_text="If the var is code or fetch here will be the error processing info",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)


FLAG_STATUS = (
    ("ACTIVE", "Active"),
    ("REVOKED", "Revoked"),
    ("EXPIRED", "Expired"),
)


class AssetFlag(models.Model):
    """
    Model to store CTF flags associated with assets.
    Each asset can have multiple flags for different users or academies.
    """

    asset = models.ForeignKey(
        Asset, on_delete=models.CASCADE, related_name="flags", help_text="The asset this flag belongs to"
    )

    flag_value = models.CharField(max_length=500, help_text="The flag string (e.g., FLAG{header.payload.signature})")

    flag_id = models.CharField(
        max_length=100,
        help_text="Unique identifier for the flag, extracted from JWT payload or generated for legacy flags",
        db_index=True,
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        help_text="The user this flag is generated for (optional)",
    )

    academy = models.ForeignKey(
        Academy,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        help_text="The academy this flag is generated for (optional)",
    )

    status = models.CharField(
        max_length=20, choices=FLAG_STATUS, default="ACTIVE", help_text="Status of the flag", db_index=True
    )

    expires_at = models.DateTimeField(
        null=True, blank=True, default=None, help_text="When the flag expires (null means no expiration)", db_index=True
    )

    revoked_at = models.DateTimeField(
        null=True, blank=True, default=None, help_text="When the flag was revoked (null means not revoked)"
    )

    revoked_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="revoked_flags",
        help_text="User who revoked this flag",
    )

    generated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="generated_flags",
        help_text="User who generated this flag",
    )

    metadata = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Additional metadata about the flag (e.g., generation parameters, usage context)",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        unique_together = [["asset", "flag_id"]]
        indexes = [
            models.Index(fields=["asset", "status"]),
            models.Index(fields=["user", "asset"]),
            models.Index(fields=["academy", "asset"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self):
        return f"Flag {self.flag_id} for asset {self.asset.slug}"

    def is_valid(self):
        """Check if the flag is currently valid (not revoked and not expired)."""
        from django.utils import timezone

        if self.status == "REVOKED":
            return False

        if self.expires_at and self.expires_at < timezone.now():
            return False

        return True

    def revoke(self, revoked_by=None):
        """Revoke this flag."""
        from django.utils import timezone

        self.status = "REVOKED"
        self.revoked_at = timezone.now()
        self.revoked_by = revoked_by
        self.save()
