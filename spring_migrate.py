#!/usr/bin/env python3
"""
spring-migrate - staged, local-only Spring Boot 2.7 -> 3.5 -> 4.0 -> 4.1 migration tool.

Everything runs on YOUR machine. The tool never uploads code anywhere. The only
network traffic is Maven/Gradle downloading OpenRewrite recipes and dependencies
from whatever repositories your build is already configured to use (pass
--build-args "-s settings.xml" to use your corporate mirror).

Commands
  scan     read-only pre-flight analysis -> Markdown/JSON report
  migrate  staged migration on a new git branch, one commit per stage
  legacy   run only the legacy-library codemods (Netflix OSS, legacy OAuth2
           resource/authorization server, id pinning, JPQL params, stale pins)
  openjpa  run only the OpenJPA -> Hibernate conversion
  fix      run only the built-in post-fixers (javax->jakarta in resources,
           spring.factories, CI/Docker/wrappers, httptrace, dialects, ...)

Python 3.9+, standard library only.
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import fnmatch
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "2.8.0"

# What each version changes for an already migrated branch (`spring_migrate.py update` prints the entries newer than the
# version recorded in .spring-migrate/state.json). Every post-fixer is idempotent, so `update` simply runs them again.
CHANGELOG = [
    ("2.8.0", "OpenJPA -> Hibernate, differences found by running the same code on both: ids allocated in blocks "
              "continue without collisions (hibernate.id.optimizer.pooled.preferred=pooled-lo; Hibernate's default read "
              "OpenJPA's counter as the end of a block and handed out ids that exist); OpenJPA's default table and column "
              "names of element collections, maps, secondary tables and @TableGenerator are written into the mapping; "
              "embedded objects whose columns are all null are empty objects after loading, not null; bulk JPQL updates "
              "increment the @Version; `= :p` / `<> :p` match null where null is passed; @Persistent on relations is "
              "mapped by the attribute's type; fetch plan settings of queries and fetch groups before find() are "
              "converted; BOOLEAN or SMALLINT on DB2 is decided per attribute from your DDL. HttpClient 5: "
              "setSSLHostnameVerifier without setSSLContext, and both next to setConnectionManager"),
    ("2.7.13", "Progress you can follow: the stages are listed at the start, each stage shows a progress bar (stage n "
               "of N, time since the start), every build and code-fix step is announced with its log, and --live "
               "streams the running build's output to the console. The dashboard shows the percentage, one bar "
               "segment per stage, the step running now, the stages still to come, and a Build output tab that "
               "follows the running build; it has a new look"),
    ("2.7.12", "Runs that did not finish, continued: a build JVM short of heap (OpenRewrite holds the whole project in "
               "memory; the JVM's default heap is a quarter of the machine's memory) spends nearly all its time "
               "collecting garbage - busy and silent, so it got up to 90 minutes. Once a build has been silent for 2 "
               "minutes its JVMs are read with jstat: 85% of a minute in garbage collection with the heap 90% full "
               "stops it as out of memory (after about 3 minutes). An OpenRewrite step that ran out of memory, that "
               "way or with an OutOfMemoryError, runs again once with -Xmx of 60% of the memory in MAVEN_OPTS, for "
               "the rest of the run"),
    ("2.7.11", "Runs that did not finish, continued: the entity model (fields and ids of the entity classes, which six "
               "fixers build in every step) scanned a whole Java file for fields once per class declared in it. One "
               "file of 400 entity classes took 19 s per build (the OpenJPA step 130 s, each post-fix step about 100 "
               "s), now 0.3 s (the steps 8-14 s); 1,500 classes took 26 s, now 0.04 s. A file is scanned once and "
               "its classes share the result (the same model on 12 projects, among them 72 files of edge cases)"),
    ("2.7.10", "The early-persist check, continued: in a method that seeds data with each entity referring to the one "
               "before (a2.setParent(a1)), every save was followed to the end of the method, and for every save the "
               "check for factory methods searched the rest of the method for 'return x;'. 2,400 such entities took 17 s "
               "per pass, now under 2 s (the whole fix 3 s); saved before they are filled, 1,600 entities took 6.6 s, now "
               "0.9 s. A save wired to an earlier one goes on exactly as the earlier one's scan, which now serves both "
               "(same results: 7,000 random methods, 3,000 random factory methods and 7,267 project files compared)"),
    ("2.7.9", "Runs that did not finish, continued: the check that moves persist()/save*() behind the code that fills "
              "the entity took time growing with the cube of the saves in one method - every statement after a save was "
              "tested with every variable collected so far, each time compiling a pattern per variable - and the fixer "
              "repeated it after every single move. One pass over a method that seeds 200 entities took 8-27 s, 400 took "
              "13 minutes, and a migration runs the check 12 times per file (3 passes in each of 4 stages) - hours; now "
              "400 take 0.02-0.6 s and 1,600 0.07-7 s, "
              "the moves of different blocks are made in the same round, and the results are the same (7,000 random "
              "methods and 7,267 project files compared; where a report named one of several variables, the old choice "
              "changed from run to run). More than 50 moves in one file were dropped without a word, "
              "now they are made (or reported); an else-if chain of 1,000+ branches stopped the whole check with a "
              "recursion error"),
    ("2.7.9", "Also quadratic before: the save()/merge() check looked up the declaration of every saved variable from "
              "the start of the method (one pass per method now; 5,000 random methods compared), and bracket matching "
              "in a file with thousands of unclosed '{' (20,000: 9 s -> 0.25 s)"),
    ("2.7.8", "Runs that did not finish: finding the methods of a Java file (for the save()/merge() analysis) took time "
              "that grew with the cube of the longest run of blanks - a long string literal or comment, blanked while "
              "scanning, took minutes to hours per file; it is linear now (7,143 files: 1,041 s -> 1.5 s, same results). "
              "Two more scans of that kind (factory methods that persist, TreeSet sorting) are linear too"),
    ("2.7.8", "All 1,327 regular expressions were timed on long repeated input; the slow ones are rewritten: the Lombok "
              "equals field scan, native-query repository methods, Jackson property names of Lombok fields, entity "
              "final methods, lambda parameter checks and more. A .properties key full of escapes (\\u00fc...) without "
              "a separator took 2^n steps. The Lombok equals check now finds the class in code (a Javadoc saying "
              "'This class ...' made it skip the entity) and no longer counts static and transient fields"),
    ("2.7.7", "A build or OpenRewrite run that prints nothing but keeps the CPU busy (OpenRewrite on a large project) "
              "is not taken for hung: it gets up to three times the idle limit; one that waits without CPU use is "
              "stopped as before"),
    ("2.7.7", "A fix that fails on unexpected code no longer ends the migration: the error goes into "
              "logs/fixer-errors.log, the report lists it as TODO and the run goes on (tested by running all fixes on "
              "thousands of damaged Java files); the OpenJPA settings of the pre-migration commit are read with one git "
              "command instead of one per file (thousands of git processes per stage on large projects - minutes, on "
              "Windows far longer); Java sources are scanned about 14 times faster"),
    ("2.7.6", "Long runs end and say what they do: builds and OpenRewrite show their progress every 5 minutes and are "
              "stopped with the JVMs' thread dumps in their log after 30 minutes without output (--idle-timeout, "
              "--build-timeout; Ctrl+C, a closed terminal and the dashboard's cancel stop them too); a parser loop on an "
              "unterminated annotation is gone; file-tree scans are cached and per-application work is done once "
              "(large projects with several applications: the OpenJPA and post-fix steps several times faster); Maven "
              "Central/SDKMAN are not asked again once they do not answer; checkpoint commits skip hooks and signing; "
              ".history, .m2, .vscode and similar folders are never walked"),
    ("2.7.6", "OpenJPA -> Hibernate: fetch joins whose owner is not selected (counts over fetch joins, ...) lose the join "
              "as OpenJPA did instead of being rejected; Page queries with join fetch get OpenJPA's count as countQuery; "
              "collection fetch joins return each parent once on Hibernate 5.6 too (distinct without DISTINCT in the "
              "SQL, removed again on Hibernate 6 together with the deleted PASS_DISTINCT_THROUGH constants); bulk "
              "update/delete through a to-one path becomes an id subquery (Hibernate 5.6 wrote invalid SQL). Hibernate "
              "7.4: paged collection-fetch queries get hibernate.query.plan.cacheable=false (they returned every row "
              "after an unpaged run)"),
    ("2.7.5", "OpenJPA -> Hibernate: query parameters of another type than the attribute are converted where they are "
              "bound, as OpenJPA did (Date/Timestamp/Calendar/Time for java.time attributes, whole numbers of another "
              "width on Hibernate 5.6) - in setParameter calls, in repository @Query methods (Spring Data expressions) "
              "and for derived query methods (renamed query method + converting default method); avg() of whole-number "
              "attributes is cast back to the attribute's type where the result is read (OpenJPA's type, DB2's value), "
              "on DB2 also in comparisons; JDBC-style '?' numbering leaves Spring Data expressions (?#{...}, :#{...}) "
              "alone"),
    ("2.7.4", "OpenJPA -> Hibernate: entities leave their transaction detached as with OpenJPA "
              "(spring.jpa.open-in-view=false), JSON of entities as with OpenJPA (Jackson's Hibernate module: unloaded "
              "associations null instead of HTTP 500, @Transient getters kept), null checks of lazy associations in "
              "controllers use Hibernate.isInitialized, views that read lazy associations are listed; JPQL select "
              "distinct ... order by an unselected value is rewritten to group by ... order by min/max(...) - OpenJPA's "
              "rows in OpenJPA's order (entity selects over to-one joins lose the distinct, Page methods get the count "
              "query Spring Data derived before)"),
    ("2.7.3", "OpenJPA -> Hibernate: casts of native query values ((Integer) row[0], (String) q.getSingleResult()) become "
              "conversions - Hibernate returns SMALLINT as Short and CHAR(1) as Character (OpenJPA: Integer, String); "
              "Hibernate 7 keeps java.sql date/time types for native queries (prefer_jdbc_datetime_types); JPQL "
              "select distinct ... order by a value that is not selected is reported (OpenJPA added it, DB2 rejects it)"),
    ("2.7.2", "Logins made in code (controllers, custom login filters) are saved in the session again - Spring Security 6 "
              "lost them with the next request. Maven builds that do not inherit spring-boot-starter-parent compile with "
              "-parameters (maven.compiler.parameters): Spring Framework 6.1+ needs the names for injection by parameter "
              "name, @RequestParam/@PathVariable without a name, SpEL #names and @Query :names. Boot 4: JSON as with "
              "Jackson 2 (spring.jackson.use-jackson2-defaults, plus a generated Jackson2JsonConfiguration for property "
              "names of acronym/lower-case accessors and the Locale format where the code has them)"),
    ("2.7.1", "The existing rows keep their format on Hibernate 6/7 (when the migration started on javax.persistence): "
              "booleans stay SMALLINT 1/0 on DB2, Instant/OffsetDateTime/ZonedDateTime stay in the JVM time zone instead of "
              "UTC, Duration stays BIGINT nanoseconds, Byte[]/Character[] attributes keep working - Hibernate's own settings in "
              "hibernate.properties, only for types the entities use and never over a setting of the project; DB2 DDL that "
              "declares BOOLEAN columns is reported instead. Security rules written for Spring Security 5 permit FORWARD "
              "and ERROR dispatches first (Security 6 authorizes them: errors of permitAll endpoints became an empty 401); "
              "with CookieCsrfTokenRepository the CSRF token handling of Security 5 is configured (JavaScript clients got 403)"),
    ("2.7.0", "Fewer manual steps. OpenJPA leftovers: openjpa.* entries translated where they are (pipe-separated maps, Spring "
              "XML maps, persistence.xml in any layout, Java put/setProperty), TransactionIsolation -> Hikari, the dead "
              "hibernate.ddl-auto key fixed, query fetch groups -> load graph hint, provider checks inside any condition, Long "
              "id variables converted, @Dependent on to-one -> cascade REMOVE, Lombok doNotUseGetters removed, tests asserting "
              "null lazy associations after clear() -> Hibernate.isInitialized. Boot 4: Undertow apps move to Tomcat, versions "
              "Boot 4 no longer manages (spring-retry, ...) are pinned and reported. Reported: new entities with a generated id "
              "whose id is set before save()/merge() (Hibernate 6.6 throws instead of inserting). With `migrate` or "
              "`spring_migrate.py legacy`: "
              "the authorization server keeps PEM signing keys (stable key ids), OAuth2RestTemplate -> RestTemplate with "
              "OAuth2ClientHttpRequestInterceptor, Ribbon and Zuul settings mapped, HystrixCommand subclasses and "
              "HystrixRequestContext -> Resilience4j"),
    ("2.6.2", "More OpenJPA leftovers rewritten: equals() with getClass() on entities -> Hibernate.getClass() (an entity was "
              "not equal to its proxy), long literal ids for Short/Integer ids -> the id type, @OrderBy on list associations "
              "read by position, JPA-provider branches reduced to the Hibernate branch, tests expecting OpenJPA exception "
              "texts -> the part Hibernate 5.6 and 6/7 share, missing '|' in pipe-separated property maps added, "
              "openjpa.* logging removed, hibernate.ejb.interceptor renamed on Hibernate 5.6 too; reported: final "
              "entities (no proxies), sorting through a TreeSet with a comparator (drops equal keys)"),
    ("2.6.1", "Code first, merge(): save()/saveAndFlush()/merge() of an entity loaded in the same transactional method is "
              "removed (saveAndFlush -> flush(); no MERGE-only cascades), merge() of a new entity -> persist(); "
              "OpenJpaMergeEventListener is only generated while risky calls remain (reported: save in a loop over an "
              "entity's collection, merge after adding to its collections), otherwise Hibernate's documented "
              "hibernate.event.merge.entity_copy_observer=allow covers several copies of a row in one merge()"),
    ("2.6.0", "OpenJPA -> Hibernate code first (--openjpa-compat code, the default): early persist()/save*()/saveAll*() are "
              "moved behind the code that fills the entity (the rest is reported with the reason), @DynamicUpdate goes on "
              "the entities that bulk UPDATEs change instead of a global setting, the early-persist emulation and "
              "hibernate.check_nullability=false are only generated while early persists remain, Hibernate.getClass(x) "
              "instead of a helper on Hibernate 6/7; --openjpa-compat listeners keeps the previous emulation"),
    ("2.5.4", "createNativeQuery(sql, Long.class) and other simple types: Hibernate 5.6 only takes entity classes there "
              "('Unknown entity: java.lang.Long'); on the OpenJPA -> Hibernate 5.6 stage the calls go through a generated "
              "NativeQueries helper that converts like OpenJPA (SMALLINT -> Long); the Boot 3 stage turns them back "
              "(Hibernate 6/7 do it themselves) and removes the helper"),
    ("2.5.3", "OpenJpaLoadEventListener goes in front of whatever LOAD listeners are registered (a library's own included) "
              "and calls them - before, it was only installed when Hibernate's default LOAD listener was there; the startup "
              "log lists every listener group the integrator changes"),
    ("2.5.2", "OpenJPA identity map: a reference that may point to a missing row (not-found=ignore, --openjpa-missing-references "
              "null) resolves to an object the session already holds for that id - e.g. a getReference(..., fakeId) placeholder "
              "- instead of null (generated OpenJpaLoadEventListener)"),
    ("2.5.1", "Generated OpenJPA classes are kept up to date also without their 'Generated by' line or when written/edited "
              "by hand: what they lack is reported, lines the tool does not generate are listed, then they are regenerated "
              "(a removed 'Generated by' line stays removed; formatting/comment/import-order changes are left alone); a branch "
              "with these classes or their META-INF/services registration counts as converted from OpenJPA; generated code "
              "uses imports instead of fully qualified names"),
    ("2.5.0", "catchup: for a branch you migrated (partly) yourself - shows per step done / partly done / missing with the "
              "evidence and runs the chosen steps on that branch (no new branch, no copy); dialog in the terminal and the dashboard"),
    ("2.4.13", "--openjpa-missing-references null: a reference to a row that does not exist reads as null like OpenJPA "
               "(not-found=ignore on every to-one reference, generated into OpenJpaSemanticsIntegrator; not lazy any more)"),
    ("2.4.12", "OpenJPA semantics: a persist cascade that reaches a detached entity keeps it as a reference (generated "
               "OpenJpaPersistEventListener) instead of 'detached entity passed to persist'; several copies of the same row "
               "in one merge() are merged instead of 'Multiple representations of the same entity'"),
    ("2.4.11", "OpenJPA update semantics: the generated integrator switches on dynamic-update for every entity - an UPDATE "
               "writes only changed columns, so bulk/native updates of other columns are no longer overwritten"),
    ("2.4.10", "Fix: the generated merge listener (2.4.7) left new objects reached by a merge cascade in place, so they were "
               "inserted twice (merge copy + original at flush); they are now swapped for the merged copy, like OpenJPA"),
    ("2.4.9", "em.find/getReference/load(x.getClass(), ...) -> EntityClasses.of(x): on a Hibernate proxy getClass() is the proxy "
              "subclass ('Unable to locate persister: ...$HibernateProxy$...')"),
    ("2.4.8", "entities with Lombok equals/hashCode: @Getter(AccessLevel.NONE) -> PROTECTED - Lombok reads getter-less fields "
              "directly, always null on Hibernate proxies (an entity was not even equal to itself)"),
    ("2.4.7", "merge() of an already managed entity no longer rebuilds its collections (JPA/OpenJPA: only the cascade runs) - "
              "fixes ConcurrentModificationException when saveAndFlush/merge runs inside a loop over an entity collection"),
    ("2.4.6", "OpenJPA semantics: deleting an entity whose NOT NULL reference points to an entity removed earlier in the same "
              "transaction no longer UPDATEs that reference to NULL first (Hibernate's extra statement, failed on NOT NULL "
              "columns); both rows are deleted as with OpenJPA"),
    ("2.4.5", "OpenJPA semantics listener warns when Hibernate is about to UPDATE a NOT NULL reference to NULL before a delete "
              "(remove() order differs from foreign-key order; OpenJPA sorted the DELETEs) and names the entity/property"),
    ("2.4.4", "Bean Validation no longer reads Hibernate proxies (their fields are always null -> false @NotNull violations "
              "such as typIntRechtsform.idRf=null): generated TraversableResolver + META-INF/validation.xml"),
    ("2.4.3", "OpenJPA semantics integrator re-checks its listeners after all integrators ran (re-registers them with a WARN if "
              "another integrator replaced the groups), logs the final listener lists and the first handled INSERT"),
    ("2.4.2", "Boot 3+: hibernate.ejb.interceptor -> hibernate.session_factory.interceptor (ignored by Hibernate 6/7); "
              "broken pipe maps (missing | before a line break) and hibernate.ddl-auto reported"),
    ("2.4.2", "update recognizes Boot 2.x branches converted from OpenJPA without a state file (pre-migration revision)"),
    ("2.4.2", "OpenJPA FlushBeforeQueries=false / IgnoreChanges=true (read from the pre-migration revision, also from "
              "jpaPropertyMap-style pipe maps) -> org.hibernate.flushMode=COMMIT: queries between persist() and filling the "
              "entity no longer write it half-filled"),
    ("2.4.1", "OpenJPA semantics: the integrator itself switches hibernate.check_nullability off at startup (a shadowed "
              "hibernate.properties or an explicit 'true' no longer defeats it) and logs that it is active"),
    ("2.4.0", "OpenJPA persist() semantics on Hibernate (generated listeners + hibernate.check_nullability=false): values set after "
              "persist() go into one INSERT at flush, persist+remove before flush writes nothing - like OpenJPA"),
    ("2.3.1", "migrate --openjpa-only: only OpenJPA -> Hibernate on the current Boot 2.x (own branch, same gates/checks); "
              "update supports such branches"),
    ("2.3.1", "OpenJPA properties set in code: already commented-out lines are no longer commented again"),
    ("2.3.1", "converted dialects: CHAR(1)/VARCHAR(1) native query results are Strings again (Hibernate 6 made them Character, "
              "so '' became ' ' or null); dialects converted by 2.2.0/2.3.0 are repaired"),
    ("2.3.0", "context smoke test after the build: missing placeholders filled from existing config/metadata/framework defaults; "
              "missing beans traced to @Profile-gated declarations (sources and jars) and reported"),
    ("2.3.0", "placeholders that upgraded company libraries newly read without a default are set (or reported) up front"),
    ("2.3.0", "OpenJPA stage: openjpa.* keys in every profile's application*.properties/yml translated; JPA provider per profile "
              "reported, any profile still on OpenJPA afterwards is BLOCKING"),
    ("2.3.0", "JPQL: date/time string literals compared with LocalDate/LocalDateTime/Date attributes -> {d '...'}/{ts '...'} "
              "(Hibernate 6: 'Cannot compare left expression of type java.time.LocalDate with ... java.lang.String')"),
    ("2.3.0", "builds start with clean (stale generated javax sources); compile autofix never edits generated files"),
    ("2.3.0", "wiring guard: classes a stage removed together with @EntityScan/@ComponentScan/@Import/... are restored member-free"),
    ("2.3.0", "strict gate: the project's CI profile/enforcer/quality checks run after the ground-truth build; "
              "RequireUpperBoundDeps aligned via the parent's version property, duplicate classes routed to banDuplicateClasses ignores"),
    ("2.3.0", "autofix: PDDocument.load, LiquibaseProperties labels/contexts, Timestamp->LocalDateTime, dead catch clauses, "
              "classes moved to another package; Spring Batch SimpleJobLauncher -> TaskExecutorJobLauncher"),
    ("2.2.0", "Spring Batch 5 LocalDateTime (getStartTime/getEndTime -> Date, .getTime()), HttpStatusCode -> HttpStatus: "
              "converted where the build reports them"),
    ("2.2.0", "DefaultResponseErrorHandler.handleError(response, HttpStatus) -> (response, HttpStatusCode, URI, HttpMethod)"),
    ("2.2.0", "HttpClient 5: HttpClientBuilder.setSSLContext/setSSLHostnameVerifier -> connection manager SSL socket factory"),
    ("2.2.0", "Spring Security 6: X-XSS-Protection block(true) -> headerValue(ENABLED_MODE_BLOCK)"),
    ("2.2.0", "PDFBox/FontBox 3: OperatorProcessor(PDFStreamEngine), getUnicodeCmap -> getUnicodeCmapLookup"),
    ("2.2.0", "constructors that now need the EntityManager (e.g. Querydsl provider beans) get the shared one (@PersistenceContext)"),
    ("2.2.0", "compile autofix runs up to 4 rounds (javac reports further errors once the first ones are fixed)"),
    ("2.2.0", "own Hibernate dialects (e.g. extends DB2390Dialect): base -> Hibernate 6 class, registerHibernateType -> "
              "resolveSqlTypeDescriptor, supportsSequences -> getSequenceSupport"),
    ("2.2.0", "--db2-platform luw|zos|ibmi: DB2 dialects follow the platform (DB2390* = z/OS, DB2400* = IBM i by default)"),
    ("2.1.0", "Querydsl querydsl-apt:jpa classifier -> jakarta (javac 'NoClassDefFoundError: javax/persistence/Entity')"),
    ("2.1.0", "annotation processors in <annotationProcessorPaths>/plugin deps -> Jakarta (Hibernate metamodel generator, persistence-api)"),
    ("2.1.0", "Java level inherited from a company parent raised to the target Java (pattern switches compiled at -source 17)"),
    ("2.1.0", "Hibernate 5 internal query classes (NativeQueryImplementor, NativeQueryImpl, ...) -> Hibernate 6 packages"),
    ("2.1.0", "unreachable pattern-switch arms ('case label is dominated') removed when the build fails on them"),
    ("2.1.0", "jaxws-maven-plugin <target>2.x -> 3.0; JAXB/JAX-WS binding versions 3.0 incl. inline .wsdl/.xsd customizations"),
    ("2.1.0", "XJC extension namespace kept (only JAXB/JAX-WS namespaces move to Jakarta); earlier wrong rewrites repaired"),
    ("2.1.0", "jaxb2-basics / maven-jaxb2-plugin / jaxws-maven-plugin -> Jakarta successors"),
    ("2.1.0", "explicit versions older than Spring Boot's managed ones removed (e.g. Logback 1.2 / SLF4J 1.7)"),
    ("2.1.0", "springdoc code and dependencies kept on the same line (1.x/2.x/3.x), also when managed in the root or a parent"),
    ("2.1.0", "ISO-8859-1 files (umlauts) keep their encoding when edited"),
]
STATE_FILE = ".spring-migrate/state.json"
AUTOFIX_ROUNDS = 4

# build output, IDE/tool state and local caches: never sources to migrate (a project-local Maven repository or VS Code's
# .history copies would be walked by every fixer, and edited)
IGNORE_DIRS = {".git", "target", "build", "node_modules", ".gradle", ".idea", ".mvn", "out", ".settings", ".m2", ".history",
               ".vscode", "bower_components", "jspm_packages", ".angular", ".next", ".nuxt", ".svelte-kit", ".cache", ".venv",
               "venv", ".tox", ".terraform", ".sonar", ".scannerwork", ".sts4-cache", ".metadata", ".npm", ".yarn", ".pnpm-store"}
MAX_FILE_BYTES = 2_000_000

# --------------------------------------------------------------------------- #
# Recipes (OpenRewrite). Names verified against docs.openrewrite.org.
# --------------------------------------------------------------------------- #
R_SPRING = "org.openrewrite.recipe:rewrite-spring"
R_MIGRATE = "org.openrewrite.recipe:rewrite-migrate-java"
R_TESTING = "org.openrewrite.recipe:rewrite-testing-frameworks"

RECIPE_2_7 = "org.openrewrite.java.spring.boot2.UpgradeSpringBoot_2_7"
RECIPE_3_5 = "org.openrewrite.java.spring.boot3.UpgradeSpringBoot_3_5"
RECIPE_4_0 = "org.openrewrite.java.spring.boot4.UpgradeSpringBoot_4_0"
RECIPE_JUNIT5 = "org.openrewrite.java.testing.junit5.JUnit4to5Migration"
RECIPE_JAVA = {17: "org.openrewrite.java.migrate.UpgradeToJava17", 21: "org.openrewrite.java.migrate.UpgradeToJava21"}


# --------------------------------------------------------------------------- #
# File helpers
# --------------------------------------------------------------------------- #
# Directory listings, reused while a directory is unchanged: creating, deleting or renaming an entry changes the
# directory's mtime, editing a file does not change the listing. Every fixer walks the project; listing and stat-ing every
# file again each time was most of the run time on large trees (and far more on Windows with on-access virus scanning).
_DIR_CACHE: dict[str, tuple[int, bool, list[str], list[Path]]] = {}


def _listing(d: str) -> tuple[list[str], list[Path]] | None:
    """(sub-directories to walk, files up to MAX_FILE_BYTES) of d - from the cache while d's mtime is unchanged."""
    try:
        mtime = os.stat(d).st_mtime_ns
    except OSError:
        _DIR_CACHE.pop(d, None)
        return None
    hit = _DIR_CACHE.get(d)
    if hit and hit[0] == mtime and not hit[1]:
        return hit[2], hit[3]
    subdirs, files = [], []
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    if e.is_dir():
                        if e.name not in IGNORE_DIRS and not e.is_symlink():     # as os.walk: no symlinked directories
                            subdirs.append(e.path)
                    elif e.stat().st_size <= MAX_FILE_BYTES:
                        files.append(Path(e.path))
                except OSError:
                    continue
    except OSError:
        return None
    # changed within the timestamp resolution of coarse file systems: a later change could keep the same mtime
    racy = time.time_ns() - mtime < 3_000_000_000
    _DIR_CACHE[d] = (mtime, racy, subdirs, files)
    return subdirs, files


def walk(root: Path):
    """Files under root (depth-first, as os.walk), without IGNORE_DIRS and files over MAX_FILE_BYTES."""
    stack = [str(root)]
    while stack:
        listing = _listing(stack.pop())
        if listing is None:
            continue
        subdirs, files = listing
        yield from files
        stack.extend(reversed(subdirs))


_ENCODING: dict[str, str] = {}


def decode_text(data: bytes) -> tuple[str, str]:
    """UTF-8 when valid, else ISO-8859-1 (the classic encoding of .properties files; lossless for every byte)."""
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def read(p: Path) -> str | None:
    try:
        text, enc = decode_text(p.read_bytes())
    except OSError:
        return None
    _ENCODING[str(p)] = enc
    return text


def write_file(p: Path, text: str):
    """Write in the encoding the file was read with, so umlauts in ISO-8859-1 files survive an edit."""
    enc = _ENCODING.get(str(p), "utf-8")
    try:
        data = text.encode(enc)
    except UnicodeEncodeError:
        if p.suffix == ".properties":   # keep the file's encoding; escape what it cannot hold, as .properties allows
            data = "".join(c if ord(c) < 256 else f"\\u{ord(c):04x}" for c in text).encode(enc)
        else:
            data = text.encode("utf-8")
    if p.name in BUILD_FILE_NAMES and not p.exists():
        fs_changed()
    p.write_bytes(data)


def rel(p: Path, root: Path) -> str:
    return p.relative_to(root).as_posix()


def matches(p: Path, globs) -> bool:
    return any(fnmatch.fnmatch(p.name, g) for g in globs)


# --------------------------------------------------------------------------- #
# Scan rules
# --------------------------------------------------------------------------- #
BUILD = ("pom.xml", "build.gradle", "build.gradle.kts", "*.gradle", "*.gradle.kts", "libs.versions.toml")
SRC = ("*.java", "*.kt", "*.groovy")
CFG = ("*.properties", "*.yml", "*.yaml")


@dataclass
class Rule:
    id: str
    title: str
    severity: str          # blocker | high | medium | info
    kind: str              # auto (tool/OpenRewrite handles it) | manual | behavior
    globs: tuple
    pattern: str
    advice: str
    rx: re.Pattern = field(init=False, repr=False)

    def __post_init__(self):
        self.rx = re.compile(self.pattern)


EE = r"(?:servlet|persistence|validation|transaction(?!\.xa)|ws\.rs|xml\.bind|mail|jms|inject|json|websocket|el|enterprise|activation|interceptor|jws)"
RULES = [
    Rule("javax-imports", "javax.* Jakarta EE imports", "high", "auto", SRC,
         r"\bjavax\.(?:" + EE[3:-1] + r"|annotation\.(?:PostConstruct|PreDestroy|Resource|Priority|Generated|security))",
         "Renamed to jakarta.* by OpenRewrite; leftovers in strings/resources are caught by the post-fixer."),
    Rule("javax-deps", "javax.* artifacts in build files", "medium", "auto", BUILD,
         r"javax\.(?:servlet|persistence|validation|transaction|xml\.bind|mail|jms)|javax\.annotation-api|javax\.annotation:|jaxb-api",
         "Replaced by jakarta equivalents; verify any pinned versions manually."),
    Rule("websecurity-adapter", "WebSecurityConfigurerAdapter (removed in Spring Security 6)", "high", "auto", SRC,
         r"WebSecurityConfigurerAdapter",
         "Converted to SecurityFilterChain beans by OpenRewrite. Review security behaviour with tests."),
    Rule("security-dsl", "Security 6 DSL (antMatchers/mvcMatchers/authorizeRequests)", "medium", "auto", SRC,
         r"\.(?:antMatchers|mvcMatchers|regexMatchers|authorizeRequests)\(",
         "Moved to requestMatchers/authorizeHttpRequests. mvcMatchers vs antMatchers semantics can differ - test authz."),
    Rule("global-method-security", "@EnableGlobalMethodSecurity", "medium", "auto", SRC,
         r"@EnableGlobalMethodSecurity", "Replaced by @EnableMethodSecurity."),
    Rule("spring-factories-autoconfig", "EnableAutoConfiguration in spring.factories (ignored in Boot 3)", "high", "auto",
         ("spring.factories",), r"EnableAutoConfiguration",
         "Converted to META-INF/spring/...AutoConfiguration.imports by the post-fixer."),
    Rule("constructor-binding", "@ConstructorBinding on classes", "medium", "auto", SRC, r"@ConstructorBinding",
         "Only needed on multi-constructor classes in Boot 3; OpenRewrite removes redundant ones."),
    Rule("junit4", "JUnit 4 (junit-vintage removed from starter-test in Boot 3)", "high", "auto", SRC + BUILD,
         r"org\.junit\.(?:Test|Before|After|BeforeClass|AfterClass|Rule|Assert|runner)|@RunWith|junit:junit|junit-vintage|<artifactId>junit</artifactId>",
         "migrate auto-adds JUnit4to5Migration when this is detected; otherwise tests silently stop running."),
    Rule("mockbean", "@MockBean / @SpyBean (deprecated in Boot 3.4, removed path in 4.x)", "medium", "auto", SRC,
         r"@(?:MockBean|SpyBean)\b", "Replaced by @MockitoBean/@MockitoSpyBean by the Boot 4 recipe."),
    Rule("spring-props", "Renamed/removed Spring Boot properties", "medium", "auto", CFG,
         r"^\s*(?:spring\.redis\.|spring\.profiles\s*[=:]|spring\.profiles\.(?!active|include|group|default)|server\.max-http-header-size|"
         r"spring\.config\.use-legacy-processing|management\.metrics\.export\.|spring\.data\.cassandra\.(?!.*\.)|spring\.elasticsearch\.rest)",
         "OpenRewrite migrates .properties/.yml keys; verify with spring-boot-properties-migrator (see report)."),
    Rule("springfox", "Springfox / Swagger 2 (incompatible with Boot 3)", "high", "auto", BUILD + SRC,
         r"springfox|@EnableSwagger2",
         "OpenRewrite SpringFoxToSpringDoc + post-fixer (OpenAPI info bean, /v3/api-docs security paths, unquoted properties)."),
    Rule("netflix-oss", "Netflix Ribbon/Hystrix/Zuul (removed from Spring Cloud)", "high", "auto", BUILD + SRC,
         r"netflix-(?:ribbon|hystrix|zuul)|starter-(?:hystrix|ribbon|zuul)|@EnableZuulProxy|@EnableHystrix|@EnableCircuitBreaker",
         "Hystrix -> Resilience4j @CircuitBreaker (+ settings), Ribbon -> LoadBalancer (listOfServers, Random/RoundRobin rules), Zuul routes -> Gateway MVC routes."),
    Rule("sleuth", "Spring Cloud Sleuth / Brave (removed)", "high", "auto", BUILD + SRC,
         r"spring-cloud-(?:starter-)?sleuth|@NewSpan|brave\.",
         "OpenRewrite MigrateCloudSleuthToMicrometerTracing (part of UpgradeSpringBoot_3_5)."),
    Rule("legacy-oauth2", "Legacy spring-security-oauth2 (Authorization/Resource server)", "high", "auto", BUILD + SRC,
         r"org\.springframework\.security\.oauth:|spring-security-oauth2-autoconfigure|@EnableAuthorizationServer|@EnableResourceServer",
         "Resource server -> oauth2ResourceServer (jwt/opaque/HMAC, audiences, authorities claim kept); client props -> spring.security.oauth2.client; authorization server -> Spring Authorization Server."),
    Rule("powermock", "PowerMock (no Jakarta / modern JDK support)", "high", "auto", BUILD + SRC, r"powermock",
         "OpenRewrite ReplacePowerMockito (part of UpgradeSpringBoot_3_5); remaining Whitebox/whenNew edge cases fail the test gate."),
    Rule("httpclient4", "Apache HttpClient 4.x (Spring 6 requires HttpClient 5)", "medium", "auto", BUILD + SRC,
         r"<artifactId>httpclient</artifactId>|org\.apache\.http\.|HttpComponentsClientHttpRequestFactory",
         "OpenRewrite UpgradeApacheHttpClient_5 (part of UpgradeSpringBoot_3_5)."),
    Rule("hibernate-gen-auto", "GenerationType.AUTO / bare @GeneratedValue (Hibernate 6 changes strategy)", "high", "auto", SRC,
         r"GenerationType\.AUTO|@GeneratedValue(?!\s*\()",
         "Hibernate 6 maps AUTO to per-entity sequences (<entity>_seq) on sequence-capable DBs -> can break existing schemas. "
         "Pinned to the Hibernate 5 sequence (hibernate_sequence, increment 1) or IDENTITY, so Hibernate 6 keeps using the existing schema."),
    Rule("hibernate-types", "Hibernate 5 type mappings (@TypeDef, @Type(type=...), hibernate-types)", "high", "auto", SRC + BUILD,
         r"@TypeDefs?\b|@Type\s*\(\s*type\s*=|hibernate-types",
         "OpenRewrite MigrateToHypersistenceUtilsHibernate6x (part of UpgradeSpringBoot_3_5)."),
    Rule("hibernate-dialect", "Explicit Hibernate dialect / legacy generator props", "medium", "auto", CFG,
         r"dialect\s*[=:]|new[_-]generator[_-]mappings|hibernate\.ejb\.",
         "Version-specific dialects -> generic ones; new_generator_mappings removed (ids are pinned instead)."),
    Rule("httpstatus", "ResponseEntity.getStatusCode() now returns HttpStatusCode", "medium", "auto", SRC,
         r"getRawStatusCode\(\)|HttpStatus\s+\w+\s*=\s*[^;]*\.getStatusCode\(\)",
         "OpenRewrite getRawStatusCode/HttpStatusCode recipes (part of UpgradeSpringBoot_3_5)."),
    Rule("webmvc-adapter", "WebMvcConfigurerAdapter (removed in Spring 6)", "high", "auto", SRC, r"WebMvcConfigurerAdapter",
         "OpenRewrite MigrateWebMvcConfigurerAdapter."),
    Rule("httptrace", "Actuator httptrace (renamed to httpexchanges)", "medium", "auto", SRC + CFG,
         r"httptrace|HttpTraceRepository", "Use HttpExchangeRepository / endpoint id 'httpexchanges'."),
    Rule("listenablefuture", "ListenableFuture (removed in Spring Framework 7 / Boot 4)", "medium", "auto", SRC,
         r"\bListenableFuture\b|ListenableFutureCallback", "Switch to CompletableFuture."),
]

RULES += [
    Rule("openjpa-deps", "OpenJPA dependencies / build plugins", "high", "auto", BUILD,
         r"org\.apache\.openjpa|openjpa-maven-plugin|<artifactId>openjpa[\w-]*</artifactId>|openjpa\.version",
         "OpenRewrite ListenableToCompletableFuture."),
    Rule("openjpa-persistence-xml", "OpenJPA provider/properties in persistence.xml", "high", "auto", ("persistence.xml",),
         r"org\.apache\.openjpa|openjpa\.",
         "Provider switched to Hibernate; known openjpa.* properties mapped, the rest commented out with a TODO."),
    Rule("openjpa-spring-adapter", "OpenJPA persistence provider / Spring adapter wiring", "high", "auto", SRC + CFG + ("*.xml",),
         r"\bOpenJpa(?:VendorAdapter|Dialect)\b|\bPersistenceProviderImpl\b|org\.apache\.openjpa\.persistence\.PersistenceProviderImpl",
         "PersistenceProviderImpl -> HibernatePersistenceProvider, OpenJpa* adapters -> Hibernate equivalents."),
    Rule("openjpa-api", "OpenJPA-specific API / annotations in code", "high", "auto", SRC,
         r"org\.apache\.openjpa|\bOpenJPA\w+",
         "OpenJPAPersistence.cast/OpenJPAEntityManager/Query/Factory -> Hibernate unwrap; @DataCache/@FetchGroup/@Persistent*/@ReadOnly/@Index/@Externalizer/@Dependent... -> JPA. FetchPlan usage is reported as residual."),
    Rule("openjpa-props-code", "openjpa.* properties set from code or application config", "medium", "auto", SRC + CFG,
         r"[\"']openjpa\.|^\s*openjpa\.",
         "Translated to javax.persistence.*/hibernate.* (or commented with the reason)."),
    Rule("openjpa-agent", "OpenJPA enhancer / javaagent in scripts or images", "medium", "auto",
         ("Dockerfile", "Dockerfile.*", "*.sh", "*.cmd", "*.bat", "*.service", "*.env", "Jenkinsfile"),
         r"javaagent[^\n]*openjpa|openjpa[-\w.]*\.jar|PCEnhancer", "Hibernate needs no enhancement agent - remove it."),
    Rule("jpql-jdbc-params", "JDBC-style '?' parameters in JPQL (rejected by Hibernate 5.3+)", "high", "auto", SRC,
         r"(?:createQuery|createNamedQuery|@NamedQuery)\b[^\n]*\"[^\"]*\?(?!\d)",
         "Numbered automatically (?1, ?2, ...) in createQuery/@Query/@NamedQuery/orm.xml."),
]

RULES += [
    # What is still genuinely manual after the codemods: the scanner reports these from the post-migration code.
    Rule("zuul-filter", "ZuulFilter implementations", "high", "manual", SRC, r"extends\s+ZuulFilter|RequestContext\.getCurrentContext",
         "Port to a Spring Cloud Gateway MVC filter function (BeforeFilterFunctions / HandlerFilterFunction)."),
    Rule("hystrix-api", "Programmatic Hystrix API", "high", "manual", SRC, r"extends\s+Hystrix(?:Observable)?Command|HystrixRequestContext",
         "Use CircuitBreakerFactory.create(name).run(supplier, fallback)."),
    Rule("ribbon-custom", "Custom Ribbon rules / server lists", "medium", "manual", SRC,
         r"implements\s+IRule|extends\s+AbstractLoadBalancerRule|IPing\b|ServerList<",
         "Implement ReactorServiceInstanceLoadBalancer / ServiceInstanceListSupplier."),
    Rule("oauth2-rest-template", "OAuth2RestTemplate (legacy client)", "medium", "manual", SRC, r"\bOAuth2RestTemplate\b|ClientCredentialsResourceDetails",
         "Use RestClient with OAuth2ClientHttpRequestInterceptor + OAuth2AuthorizedClientManager."),
    Rule("openjpa-fetchplan", "OpenJPA FetchPlan / FetchConfiguration", "medium", "manual", SRC, r"\b(?:JDBC)?FetchPlan\b|FetchConfiguration",
         "Use an EntityGraph hint (jakarta.persistence.fetchgraph) or JOIN FETCH."),
]

CHECKLIST = [
    "Trailing slashes: a TrailingSlashCompatibilityConfig filter keeps /users/ working; remove it once clients no longer send trailing slashes.",
    "Hibernate 6: `ORDER BY`/HQL parsing is stricter; native-query result mapping and sequence naming changed. Run integration tests against your real DB engine (Testcontainers).",
    "Run once with `spring-boot-properties-migrator` on the classpath (runtime scope) to surface leftover property renames, then remove it.",
    "Actuator/Micrometer: metric and tag names changed in places; verify dashboards and alerts.",
    "Third-party libraries not managed by Boot (internal starters, Lombok, MapStruct, Querydsl, Flyway/Liquibase plugins, OpenAPI generators): confirm Jakarta-compatible versions.",
    "Container/runtime: base images, JAVA_HOME in CI, app servers (Tomcat 10.1+/Jetty 12+ required for Jakarta EE 10).",
    "Spring Boot 4.0 modularised the starters and autoconfiguration; if you hit missing beans after the 4.0 stage, check the official 4.0 migration guide.",
]


@dataclass
class Finding:
    rule: Rule
    hits: list  # (relpath, line_no, snippet)


def detect_build(root: Path) -> dict:
    info = {"tool": None, "boot_version": None, "java_version": None, "modules": 0, "wrapper": None, "notes": []}
    poms = [p for p in walk(root) if p.name == "pom.xml"]
    gradles = [p for p in walk(root) if p.name in ("build.gradle", "build.gradle.kts")]
    info["modules"] = len(poms) or len(gradles)
    if poms:
        info["tool"] = "maven"
    elif gradles:
        info["tool"] = "gradle"
    for p in poms + gradles:
        t = read(p) or ""
        if not info["boot_version"]:
            m = re.search(r"<artifactId>spring-boot-starter-parent</artifactId>\s*<version>([^<]+)</version>", t) \
                or re.search(r"<artifactId>spring-boot-dependencies</artifactId>\s*<version>([^<]+)</version>", t) \
                or re.search(r"org\.springframework\.boot['\"]\)?\s*version\s*\(?['\"]([\d.]+[\w.\-]*)['\"]", t) \
                or re.search(r"springBootVersion\s*=\s*['\"]([^'\"]+)['\"]", t)
            if m:
                info["boot_version"] = m.group(1)
        if not info["java_version"]:
            m = re.search(r"<java\.version>([^<]+)</java\.version>", t) \
                or re.search(r"<maven\.compiler\.(?:release|source)>([^<]+)</maven\.compiler\.(?:release|source)>", t) \
                or re.search(r"sourceCompatibility\s*=\s*['\"]?(?:JavaVersion\.VERSION_)?([\d._]+)", t) \
                or re.search(r"JavaLanguageVersion\.of\((\d+)\)", t)
            if m:
                info["java_version"] = m.group(1).replace("_", ".")
    for w in ("mvnw", "gradlew"):
        if (root / w).exists():
            info["wrapper"] = w
    mw = root / ".mvn/wrapper/maven-wrapper.properties"
    if mw.exists():
        m = re.search(r"apache-maven-([\d.]+)-bin", read(mw) or "")
        if m:
            v = tuple(int(x) for x in m.group(1).split(".")[:3] if x.isdigit())
            if v < (3, 6, 3):
                info["notes"].append(f"Maven wrapper is {m.group(1)}; Spring Boot 3.x needs Maven 3.6.3+.")
    gw = root / "gradle/wrapper/gradle-wrapper.properties"
    if gw.exists():
        m = re.search(r"gradle-([\d.]+)-", read(gw) or "")
        if m:
            info["notes"].append(f"Gradle wrapper is {m.group(1)}; check Boot 3.5/4.0 minimum Gradle versions in the release notes.")
    return info


def scan(root: Path) -> dict:
    findings: dict[str, Finding] = {r.id: Finding(r, []) for r in RULES}
    files = list(walk(root))
    for p in files:
        applicable = [r for r in RULES if matches(p, r.globs)]
        if not applicable:
            continue
        text = read(p)
        if text is None:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for r in applicable:
                if r.rx.search(line):
                    findings[r.id].hits.append((rel(p, root), i, line.strip()[:140]))
    info = detect_build(root)
    return {"info": info, "findings": findings, "files": len(files), "root": root}


SEV_ORDER = {"blocker": 0, "high": 1, "medium": 2, "info": 3}
KIND_LABEL = {"auto": "automatic", "manual": "MANUAL", "behavior": "BEHAVIOUR CHANGE"}


def render_scan(result: dict, title="Spring migration pre-flight scan") -> str:
    info, fnd = result["info"], result["findings"]
    out = [f"# {title}", ""]
    out += [f"- Build tool: **{info['tool'] or 'unknown'}** ({info['modules']} module(s))",
            f"- Spring Boot: **{info['boot_version'] or 'not detected'}**",
            f"- Java (source level): **{info['java_version'] or 'not detected'}**",
            f"- Files scanned: {result['files']}", ""]
    for n in info["notes"]:
        out.append(f"> {n}")
    hits = [f for f in fnd.values() if f.hits]
    hits.sort(key=lambda f: (SEV_ORDER[f.rule.severity], f.rule.id))
    manual = [f for f in hits if f.rule.kind != "auto"]
    auto = [f for f in hits if f.rule.kind == "auto"]
    out += ["", f"## Summary: {len(manual)} item(s) need human work, {len(auto)} handled automatically", ""]

    def block(f: Finding):
        r = f.rule
        files = sorted({h[0] for h in f.hits})
        s = [f"### [{r.severity.upper()}] {r.title} - {KIND_LABEL[r.kind]}",
             f"{len(f.hits)} occurrence(s) in {len(files)} file(s). {r.advice}", ""]
        for path, ln, snip in f.hits[:8]:
            s.append(f"- `{path}:{ln}` `{snip}`")
        if len(f.hits) > 8:
            s.append(f"- ... and {len(f.hits) - 8} more")
        s.append("")
        return s

    if manual:
        out += ["## Needs human attention", ""]
        for f in manual:
            out += block(f)
    if auto:
        out += ["## Handled automatically by `migrate`", ""]
        for f in auto:
            out += block(f)
    if openjpa_present(result):
        out += openjpa_section(result["root"])
    out += ["## Always review (cannot be detected statically)", ""]
    out += [f"- {c}" for c in CHECKLIST]
    return "\n".join(out) + "\n"


def scan_counts(result: dict) -> dict:
    return {k: len(v.hits) for k, v in result["findings"].items() if v.hits}


# --------------------------------------------------------------------------- #
# Post-fixers (pure Python, idempotent)
# --------------------------------------------------------------------------- #
JAVAX_RX = re.compile(
    r"\bjavax\.(?P<pkg>servlet|persistence|validation|transaction(?!\.xa)|ws\.rs|xml\.bind|mail|jms|inject|json|websocket|el|"
    r"enterprise|activation|interceptor|jws|annotation\.(?:PostConstruct|PreDestroy|Resource|Resources|Priority|Generated|ManagedBean|security))"
)
JAVAX_FILES = ("*.java", "*.kt", "*.xml", "*.properties", "*.yml", "*.yaml", "*.factories", "*.imports", "*.tld", "*.jsp", "*.xhtml", "*.sql")


def fix_javax_residuals(root: Path) -> list[str]:
    changes = []
    for p in walk(root):
        in_services = "META-INF/services" in p.as_posix()
        if not (matches(p, JAVAX_FILES) or in_services):
            continue
        if p.name == "pom.xml":
            continue  # dependency coordinates are handled by OpenRewrite, versions need human eyes
        text = read(p)
        if not text or "javax." not in text:
            continue
        new, n = JAVAX_RX.subn(lambda m: "jakarta." + m.group("pkg"), text)
        if n:
            write_file(p, new)
            changes.append(f"{rel(p, root)}: {n} javax->jakarta replacement(s)")
    return changes


def fix_spring_factories(root: Path) -> list[str]:
    changes = []
    key_rx = re.compile(r"^\s*org\.springframework\.boot\.autoconfigure\.EnableAutoConfiguration\s*[=:]\s*(.*)$")
    for f in walk(root):
        if f.name != "spring.factories" or f.parent.name != "META-INF":
            continue
        lines = (read(f) or "").splitlines()
        kept, classes, i = [], [], 0
        while i < len(lines):
            m = key_rx.match(lines[i])
            if not m:
                kept.append(lines[i]); i += 1; continue
            value = m.group(1)
            while value.rstrip().endswith("\\") and i + 1 < len(lines):
                value = value.rstrip()[:-1] + lines[i + 1].strip()
                i += 1
            i += 1
            classes += [c.strip() for c in value.split(",") if c.strip()]
        if not classes:
            continue
        imports = f.parent / "spring" / "org.springframework.boot.autoconfigure.AutoConfiguration.imports"
        imports.parent.mkdir(parents=True, exist_ok=True)
        existing = [l.strip() for l in (read(imports) or "").splitlines() if l.strip()]
        merged = existing + [c for c in classes if c not in existing]
        write_file(imports, "\n".join(merged) + "\n")
        remaining = [l for l in kept if l.strip() and not l.strip().startswith("#")]
        if remaining:
            write_file(f, "\n".join(kept).rstrip() + "\n")
        else:
            f.unlink()
        changes.append(f"{rel(f, root)}: moved {len(classes)} auto-configuration(s) to {rel(imports, root)}")
    return changes


def fix_ci_java(root: Path, java: int) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    old = r"(?:8|1\.8|11)"
    for p in walk(root):
        path = p.as_posix()
        text = read(p)
        if text is None:
            continue
        new = text
        if ".github/workflows/" in path and p.suffix in (".yml", ".yaml"):
            new = re.sub(rf"(java-version:\s*)(['\"]?){old}\2(\s*(?:#.*)?)$", rf"\g<1>\g<2>{java}\g<2>\g<3>", new, flags=re.M)
        elif p.name == ".java-version":
            new = re.sub(rf"^\s*{old}(\.\d+)*\s*$", f"{java}\n", new)
        elif p.name == "Dockerfile" or p.name.startswith("Dockerfile.") or p.suffix == ".dockerfile":
            out = []
            for line in new.splitlines():
                if line.lstrip().upper().startswith("FROM"):
                    if "openjdk" in line.lower():
                        todo.append(f"{rel(p, root)}: `{line.strip()}` uses the deprecated openjdk image - switch to eclipse-temurin:{java}")
                    else:
                        line = re.sub(r"(?i)((?:jdk|jre|temurin|corretto|zulu|liberica|semeru|sapmachine)[-:]?)(8|11)(?!\d|\.\d)",
                                      rf"\g<1>{java}", line)
                out.append(line)
            new = "\n".join(out) + ("\n" if text.endswith("\n") else "")
        elif p.name in (".sdkmanrc", ".tool-versions", "Jenkinsfile", "azure-pipelines.yml", ".gitlab-ci.yml", "bitbucket-pipelines.yml", ".travis.yml"):
            if re.search(r"(?i)(java|jdk|openjdk)\W{0,12}(8|11)\b|temurin-(8|11)", text):
                todo.append(f"{rel(p, root)}: pins an old JDK - update to {java} by hand")
        if new != text:
            write_file(p, new)
            changes.append(f"{rel(p, root)}: Java version -> {java}")
    return changes, todo


def run_fixers(root: Path, java: int, boot_line: str = "3.5", base_rev: str | None = None,
               trailing_slash: bool = False, stage_rev: str | None = None, boot_version: str | None = None,
               extra: list[str] | None = None, db2_platform: str | None = None,
               openjpa_semantics: bool = True, missing_refs: str | None = None,
               compat: str | None = None) -> tuple[list[str], list[str]]:
    """Post-fixers after a stage's OpenRewrite recipes. Idempotent."""
    changes = fix_spring_factories(root) + fix_javax_residuals(root)
    cc, todo = fix_containers_and_ci(root, java)
    ci, todo2 = fix_ci_java(root, java)
    changes += cc + ci
    changes += fix_quoted_properties(root, base_rev)
    changes += fix_springdoc_leftovers(root)
    changes += fix_springdoc(root, boot_line)
    changes += fix_hibernate6_types(root)
    jc, jt = fix_jaxb_tooling(root)
    changes += jc
    todo_extra = jt
    if not boot_line.startswith("2"):
        if openjpa_semantics and migrated_from_openjpa(root):
            compat = compat or read_state(root).get("openjpa_compat") or "code"
            oj_settings = original_openjpa_settings(root)
            for fn in (openjpa_property_maps, openjpa_persistence_xml, openjpa_config_properties, fix_openjpa_default_names,
                       fix_openjpa_id_blocks, fix_openjpa_code_leftovers):
                oc_, ot_ = fn(root)
                changes += oc_
                todo_extra += ot_
            if compat != "listeners":
                ec_, et_ = fix_early_persists(root)
                changes += ec_
                todo_extra += et_
                mc_, mt_ = fix_redundant_merges(root)
                changes += mc_
                todo_extra += mt_
            sc_, st_ = fix_openjpa_semantics(root, boot_line, missing_refs, compat)
            changes += sc_
            todo_extra += st_
            fc_, ft_ = fix_openjpa_query_flush(root, oj_settings)
            changes += fc_
            todo_extra += ft_
            lc2_, lt2_ = fix_lombok_entity_equals(root)
            changes += lc2_
            todo_extra += lt2_
            gc_, gt_ = fix_proxy_getclass_lookups(root, hibernate5=False)
            changes += gc_
            todo_extra += gt_
        jd_, jdt_ = fix_fetch_join_distinct(root)      # before fix_distinct_order_by: the DISTINCT is Hibernate 5's
        changes += jd_
        todo_extra += jdt_
        if boot_line.startswith("4"):
            pc7_, _ = fix_paged_fetch_plan_cache(root)
            changes += pc7_
        if migrated_from_openjpa(root):
            for fn in (fix_null_embeddeds, fix_bulk_update_versions, fix_null_query_parameters):
                bc_, bt_ = fn(root)
                changes += bc_
                todo_extra += bt_
            fj_, fjt_ = fix_fetch_joins(root)
            changes += fj_
            todo_extra += fjt_
            rc_, _ = fix_native_result_casts(root)
            changes += rc_
            dc3_, dt3_ = fix_distinct_order_by(root)
            changes += dc3_
            todo_extra += dt3_
            pc_, pt_ = fix_query_parameter_types(root, 7 if boot_line.startswith("4") else 6)
            changes += pc_
            todo_extra += pt_
            ac_, at_ = fix_jpql_avg_types(root)
            changes += ac_
            todo_extra += at_
        ec2_, et2_ = fix_entity_json(root, 7 if boot_line.startswith("4") else 6)
        changes += ec2_
        todo_extra += et2_
        lc_, lt_ = fix_hibernate_legacy_settings(root)
        changes += lc_
        todo_extra += lt_
        sc2_, st2_ = fix_hibernate5_storage(root)
        changes += sc2_
        todo_extra += st2_
        nc_, nt_ = fix_native_scalar_queries(root, hibernate5=False)
        changes += nc_
        todo_extra += nt_
        changes += fix_jpql_temporal_literals(root)
        if boot_line.startswith("4"):
            ndc_, ndt_ = fix_native_datetime_types(root)
            changes += ndc_
            todo_extra += ndt_
        if not migrated_from_openjpa(root):            # OpenJPA's merge() failed for a missing row as well (3.2: verified)
            _, mt2_ = check_generated_id_merges(root)
            todo_extra += mt2_
        dc_, dt_ = fix_custom_dialects(root, db2_platform)
        changes += dc_
        todo_extra += dt_
    changes += fix_jaxws_target(root)
    if boot_version:
        lrepo = local_repository(extra or [], os.environ.copy())
        ac, at = fix_annotation_processors(root, boot_version, lrepo)
        changes += ac
        todo_extra += at
        dc, dt = fix_downgraded_boot_managed(root, boot_version, lrepo)
        changes += dc
        todo_extra += dt
    changes += fix_httptrace(root)
    changes += fix_httpclient5_checked(root)
    if not boot_line.startswith("2"):
        hc, ht = fix_httpclient5_ssl(root)
        changes += hc
        todo_extra += ht
        changes += fix_xss_block(root)
        dc2_, dt2_ = fix_security_dispatch_types(root)
        changes += dc2_
        todo_extra += dt2_
        cc2_, ct2_ = fix_security_csrf_cookie(root)
        changes += cc2_
        todo_extra += ct2_
        xc_, xt_ = fix_security_context_save(root)
        changes += xc_
        todo_extra += xt_
        if boot_line.startswith("4"):
            jc_, jt_ = fix_jackson2_json(root)
            changes += jc_
            todo_extra += jt_
        changes += fix_batch5_launcher(root)
        changes += fix_response_error_handler(root)
    changes += fix_hibernate_props(root, db2_platform)
    changes += fix_build_wrappers(root, boot_line)
    changes += fix_spring_cloud_train(root, boot_line)
    changes += fix_third_party(root)
    changes += fix_temporary_versions(root)
    if boot_line.startswith("4"):
        changes += fix_boot4_aspectj(root, stage_rev)
        changes += fix_sas_configurer_package(root)
        uc, ut = fix_boot4_undertow(root)
        changes += uc
        todo_extra += ut
    if trailing_slash:
        changes += fix_trailing_slash(root)
    return changes, todo + todo2 + todo_extra


_WRAPPER_VERSION_RX = re.compile(r"@Version\b(?:\s*@\w+(?:\([^)]*\))?)*\s+(?:(?:private|protected|public)\s+)?"
                                 r"(?:Long|Integer|Short|Timestamp|Instant|LocalDateTime|OffsetDateTime|Date)\b")


def check_generated_id_merges(root: Path) -> tuple[list[str], list[str]]:
    """Hibernate 6.6: merge() of an entity with a generated id whose row does not exist throws OptimisticLockException
    (Hibernate 5.6 inserted it with a new id); Spring Data's save() merges entities whose id is set. Reported: code that
    creates an entity, sets its id and saves/merges it - only the code knows whether it meant "update" or "insert"."""
    srcs = {p: read(p) or "" for p in java_sources(root, main_only=True)}
    own, parent, versioned = {}, {}, set()
    for p, s in srcs.items():
        if not re.search(r"@(?:Entity|MappedSuperclass)\b", s):
            continue
        cm = re.search(r"\bclass\s+(\w+)(?:\s*<[^>{]*>)?(?:\s+extends\s+(\w+))?", java_code_mask(s))
        if cm:
            own[cm.group(1)] = "@GeneratedValue" in s
            parent[cm.group(1)] = cm.group(2)
            if _WRAPPER_VERSION_RX.search(s):
                versioned.add(cm.group(1))

    def inherited(c, flags):
        for _ in range(10):
            if c is None or c in flags:
                return c is not None
            c = parent.get(c)
        return False
    gen = {c for c in own if inherited(c, {k for k, v in own.items() if v})}  # @GeneratedValue here or in a superclass
    todo = []
    for p, s in srcs.items():
        if not gen or not re.search(r"\b(?:save|saveAndFlush|merge)\s*\(", s):
            continue
        mask = java_code_mask(s)
        for nm in re.finditer(r"\b(\w+)\s*=\s*(?:new\s+(\w+)\s*(?:<[^>]*>)?\s*\(|(\w+)\s*\.\s*builder\s*\(\s*\))", mask):
            var, cls = nm.group(1), nm.group(2) or nm.group(3)
            if cls not in gen:
                continue
            depth, end = 0, len(mask)
            for j in range(nm.end(), len(mask)):  # end of the enclosing block
                if mask[j] == "{":
                    depth += 1
                elif mask[j] == "}":
                    if depth == 0:
                        end = j
                        break
                    depth -= 1
            seg = mask[nm.end():end]
            if nm.group(3):  # builder: the id is set in the chain
                stmt = seg[:seg.find(";") + 1]
                idm = re.search(r"\.\s*id\s*\(\s*(?!null\s*\))", stmt)
                after = seg[len(stmt):] if idm else ""
            else:
                idm = re.search(r"\b" + re.escape(var) + r"\s*\.\s*setId\s*\(\s*(?!null\s*\))", seg)
                after = seg[idm.end():] if idm else ""
            vm = re.search(r"\.\s*(save|saveAndFlush|merge)\s*\(\s*" + re.escape(var) + r"\s*\)", after)
            if not vm or (vm.group(1) != "merge" and inherited(cls, versioned)):  # wrapper @Version: save() persists
                continue
            line = s.count("\n", 0, nm.start()) + 1
            how = "merged" if vm.group(1) == "merge" else f"passed to {vm.group(1)}() (Spring Data merges entities whose id is set)"
            todo.append(f"{rel(p, root)}:{line}: a new {cls} gets its id set and is {how} - {cls} has a generated id, so "
                        f"Hibernate 6.6 throws OptimisticLockException when no row has that id (Hibernate 5.6 inserted it with "
                        f"a new id). Change the loaded row (findById) for an update, leave the id null for a new row")
    return [], todo

def run_legacy_codemods(root: Path, phase: str = "pre") -> tuple[list[str], list[str]]:
    """Replacements for libraries that do not exist on Boot 3.
    pre:  on the Boot 2.7 code, before the 3.5 recipes (the result must still compile on 2.7 - the rewrite plugin compiles first).
    post: after the 3.5 recipes, for generated code that only compiles on Boot 3 (Spring Authorization Server)."""
    changes, todo = [], []
    fns = {"pre": (cm_stale_version_pins, cm_pin_generated_ids, cm_jpql_positional, cm_netflix, cm_legacy_oauth2, cm_openjpa_agent,
                   cm_springdoc_inline_versions),
           "post": (cm_authorization_server,)}[phase] if phase != "all" else \
        (cm_stale_version_pins, cm_pin_generated_ids, cm_jpql_positional, cm_netflix, cm_authorization_server, cm_legacy_oauth2, cm_openjpa_agent)
    for fn in fns:
        c, t = fn(root)
        changes += c
        todo += t
    return changes, todo


# --------------------------------------------------------------------------- #
# OpenJPA -> Hibernate
# --------------------------------------------------------------------------- #
OPENJPA_STAGE = "1b-openjpa-hibernate"
HIBERNATE_PROVIDER = "org.hibernate.jpa.HibernatePersistenceProvider"

OPENJPA_SUGGEST = {
    "PersistenceProviderImpl": "converted automatically -> org.hibernate.jpa.HibernatePersistenceProvider",
    "OpenJPAEntityManager": "EntityManager.unwrap(org.hibernate.Session.class)",
    "OpenJPAEntityManagerSPI": "EntityManager.unwrap(org.hibernate.Session.class)",
    "OpenJPAEntityManagerFactory": "EntityManagerFactory.unwrap(org.hibernate.SessionFactory.class)",
    "OpenJPAEntityManagerFactorySPI": "EntityManagerFactory.unwrap(org.hibernate.SessionFactory.class)",
    "OpenJPAPersistence": "standard Persistence / EntityManager.unwrap(...)",
    "OpenJPAQuery": "Query.unwrap(org.hibernate.query.Query.class)",
    "FetchPlan": "JPA EntityGraph or JOIN FETCH",
    "DataCache": "@Cacheable + explicit Hibernate 2nd-level cache provider",
    "QueryResultCache": "Hibernate query cache (hint org.hibernate.cacheable)",
    "ReadOnly": "@org.hibernate.annotations.Immutable (semantics differ)",
    "Persistent": "standard @Basic / @ElementCollection / @OneToMany ...",
    "PersistentCollection": "@ElementCollection / @OneToMany",
    "PersistentMap": "@ElementCollection / @ManyToMany + @MapKeyColumn",
    "ElementDependent": "cascade = REMOVE / orphanRemoval = true",
    "Dependent": "cascade = REMOVE / orphanRemoval = true",
    "KeyDependent": "cascade = REMOVE on map values",
    "Externalizer": "AttributeConverter (@Convert)",
    "Factory": "AttributeConverter (@Convert)",
    "ExternalValues": "AttributeConverter / enum mapping",
    "Index": "@Table(indexes = @javax.persistence.Index(...))",
    "ForeignKey": "@JoinColumn(foreignKey = @javax.persistence.ForeignKey(...))",
    "Strategy": "no direct equivalent (custom UserType / AttributeConverter)",
    "ContainerTable": "@CollectionTable",
    "ElementJoinColumn": "@JoinColumn on the collection mapping",
    "LRS": "no equivalent; use paging queries instead of large-result-set collections",
    "FetchAttribute": "EntityGraph attribute nodes", "FetchGroup": "EntityGraph", "LoadFetchGroup": "EntityGraph",
    "Type": "@org.hibernate.annotations.Type / AttributeConverter",
    "InstanceCallbacks": "JPA @PostLoad/@PrePersist callbacks",
}

OPENJPA_CHECKLIST = [
    "**ID generation (data risk):** OpenJPA's AUTO/TABLE strategies use its own `OPENJPA_SEQUENCE_TABLE`; Hibernate uses `hibernate_sequence` "
    "(or per-entity sequences after the Hibernate 6 stage). Starting from 1 will collide with existing rows. For every entity listed "
    "in the ID table, define an explicit generator or initialise the new sequence/table to max(id)+1 (e.g. with Flyway/Liquibase) before go-live.",
    "**Schema mapping:** OpenJPA's default table/column naming and type mapping differ from Hibernate's (booleans, `byte[]`/LOBs, enums, "
    "`Date` vs `Timestamp`, `char`). Run the migrated app against a copy of the production schema with `spring.jpa.hibernate.ddl-auto=validate` "
    "(or `hibernate.hbm2ddl.auto=validate`) and fix every mismatch.",
    "**Lazy loading / detachment:** OpenJPA read lazy associations it had not loaded as null after the transaction; Hibernate "
    "keeps proxies there that throw `LazyInitializationException`. Handled where it shows: `spring.jpa.open-in-view=false` keeps "
    "OpenJPA's transaction boundaries, Jackson's Hibernate module writes such associations as null in JSON, null checks in "
    "controllers use `Hibernate.isInitialized`, views that read them are listed. Other code that reads them after the transaction "
    "must load them in it (join fetch / `@EntityGraph`). `@Basic(fetch=LAZY)` is loaded eagerly without bytecode enhancement.",
    "**Collections:** Hibernate `List` mappings without `@OrderColumn` behave as bags (duplicates with JOIN FETCH, no stable order). Add `ORDER BY`/`@OrderBy`.",
    "**Queries:** Hibernate is stricter about JPQL (parameter style, implicit joins, `SELECT` aliasing). Run every named/dynamic query, "
    "and any `FetchPlan`/query-hint usage needs a Hibernate rewrite.",
    "**Caching:** OpenJPA DataCache/QueryCache settings were dropped. Re-introduce caching deliberately via a Hibernate cache provider if you relied on it.",
    "**Transactions & locking:** verify optimistic-lock (`@Version`) columns and pessimistic lock timeouts; flush behaviour before queries differs slightly.",
    "**Test against your real database engine** (Testcontainers), not only H2.",
]

# <property name="openjpa.X" value="..."/> in any layout: attributes in either order, over several lines, '' or "" quotes,
# self-closing or with </property>
_PROP_RX = re.compile(r"""^(?P<ind>[ \t]*)<property\s+(?:name\s*=\s*(?P<q1>["'])(?P<n>openjpa\.[^"']+)(?P=q1)\s+value\s*=\s*(?P<q2>["'])(?P<v>.*?)(?P=q2)"""
                      r"""|value\s*=\s*(?P<q3>["'])(?P<v2>.*?)(?P=q3)\s+name\s*=\s*(?P<q4>["'])(?P<n2>openjpa\.[^"']+)(?P=q4))"""
                      r"""\s*(?:/>|>\s*</property\s*>)[ \t]*$""", re.M | re.S)
_STD = {"openjpa.ConnectionURL": "javax.persistence.jdbc.url", "openjpa.ConnectionDriverName": "javax.persistence.jdbc.driver",
        "openjpa.ConnectionUserName": "javax.persistence.jdbc.user", "openjpa.ConnectionPassword": "javax.persistence.jdbc.password",
        "openjpa.jdbc.Schema": "hibernate.default_schema"}
# OpenJPA's own DBDictionary aliases: the dialect is detected by Hibernate (a custom dictionary class carries custom behaviour)
_OJ_DICTS = {"access", "db2", "derby", "empress", "foxpro", "h2", "hsql", "informix", "ingres", "jdatastore", "mariadb", "maxdb",
             "mysql", "oracle", "pointbase", "postgres", "sqlserver", "sybase", "soliddb", "cache", "firebird", "interbase", "hana"}
_OJ_DICT_CLASSES = re.compile(r"org\.apache\.openjpa\.jdbc\.sql\.\w+Dictionary$")
_OJ_ISO = {"read-committed": "TRANSACTION_READ_COMMITTED", "read-uncommitted": "TRANSACTION_READ_UNCOMMITTED",
           "repeatable-read": "TRANSACTION_REPEATABLE_READ", "serializable": "TRANSACTION_SERIALIZABLE"}
# settings that only steer OpenJPA itself (enhancement, its own pool/caches/internals, schema tooling, detach/rollback
# bookkeeping): nothing to carry over
_OJ_INTERNAL = {
    "openjpa.RuntimeUnenhancedClasses": "no bytecode enhancement in Hibernate", "openjpa.DynamicEnhancementAgent": "no bytecode enhancement in Hibernate",
    "openjpa.Multithreaded": "an EntityManager is never shared between threads in Spring",
    "openjpa.ConnectionRetainMode": "Spring/Hibernate manage the connection per transaction",
    "openjpa.TransactionMode": "Spring manages transactions", "openjpa.ManagedRuntime": "Spring manages transactions",
    "openjpa.ConnectionFactoryProperties": "settings of OpenJPA's own connection factory (SQL pretty-printing etc.)",
    "openjpa.ConnectionFactoryName": "the DataSource comes from Spring", "openjpa.ConnectionFactory2Name": "the DataSource comes from Spring",
    "openjpa.ConnectionFactoryMode": "the DataSource comes from Spring", "openjpa.jdbc.DriverDataSource": "the DataSource comes from Spring",
    "openjpa.MetaDataFactory": "Spring/Hibernate find the entities by package scan",
    "openjpa.MetaDataRepository": "OpenJPA metadata internals", "openjpa.jdbc.MappingDefaults": "only affects OpenJPA's schema generation",
    "openjpa.jdbc.SchemaFactory": "only affects OpenJPA's schema reflection", "openjpa.jdbc.Schemas": "only affects OpenJPA's schema reflection",
    "openjpa.jdbc.MappingFactory": "OpenJPA metadata internals", "openjpa.jdbc.UpdateManager": "OpenJPA statement ordering/batching internals",
    "openjpa.jdbc.EagerFetchMode": "Hibernate fetches as mapped (FetchType / @Fetch)", "openjpa.jdbc.SubclassFetchMode": "Hibernate fetches as mapped",
    "openjpa.jdbc.ResultSetType": "Hibernate uses forward-only result sets", "openjpa.jdbc.FetchDirection": "Hibernate uses forward-only result sets",
    "openjpa.jdbc.LRSSize": "no large-result-set collections in Hibernate", "openjpa.jdbc.QuerySQLCache": "Hibernate caches its own SQL",
    "openjpa.QueryCompilationCache": "Hibernate caches compiled queries itself", "openjpa.DataCacheManager": "no OpenJPA data cache",
    "openjpa.DataCacheTimeout": "no OpenJPA data cache", "openjpa.RefreshFromDataCache": "no OpenJPA data cache",
    "openjpa.RemoteCommitProvider": "no OpenJPA data cache", "openjpa.BrokerFactory": "OpenJPA internals", "openjpa.BrokerImpl": "OpenJPA internals",
    "openjpa.ClassResolver": "OpenJPA internals", "openjpa.ProxyManager": "OpenJPA internals", "openjpa.SavepointManager": "OpenJPA internals",
    "openjpa.Instrumentation": "OpenJPA internals", "openjpa.Specification": "OpenJPA internals", "openjpa.Id": "OpenJPA internals",
    "openjpa.Sequence": "id generation is mapped on the entities (see the ID generation table)",
    "openjpa.Optimistic": "Hibernate uses optimistic transactions (@Version)", "openjpa.RetainState": "OpenJPA internals",
    "openjpa.RetryClassRegistration": "OpenJPA internals", "openjpa.AutoClear": "OpenJPA internals",
    "openjpa.NontransactionalRead": "Hibernate reads outside transactions as well", "openjpa.NontransactionalWrite": "OpenJPA internals",
    "openjpa.AutoDetach": "Spring closes the EntityManager at the end of the transaction - entities detach then, as with AutoDetach=close/commit",
    "openjpa.DetachState": "Hibernate keeps unloaded attributes of detached entities as uninitialized proxies/collections",
    "openjpa.RestoreState": "Spring discards the EntityManager after a rollback",
    "openjpa.Compatibility": "flags for OpenJPA's own backwards compatibility",
    "openjpa.PostLoadOnMerge": "handled where it matters (see the PostLoadOnMerge note)",
    "openjpa.jdbc.TransactionIsolation": "the isolation level belongs to the connection pool (see the isolation note)",
    "openjpa.FlushBeforeQueries": "flush behaviour is set in hibernate.properties (org.hibernate.flushMode)",
    "openjpa.IgnoreChanges": "flush behaviour is set in hibernate.properties (org.hibernate.flushMode)",
    "openjpa.ReadLockLevel": "lock modes are requested per query/find in JPA", "openjpa.WriteLockLevel": "lock modes are requested per query/find in JPA",
    "openjpa.LockManager": "Hibernate locks per LockModeType (optimistic @Version by default)",
    "openjpa.InitializeEagerly": "OpenJPA internals", "openjpa.EntityManagerFactoryPool": "OpenJPA internals",
}


def openjpa_note_is_info(note: str | None) -> bool:
    """A note that needs no action: the setting was translated, is handled elsewhere, or only steered OpenJPA itself."""
    return not note or note.startswith(("dropped:", "handled:"))


def map_openjpa_property(name: str, value: str):
    """-> (list of (key, value) to emit, note or None). Notes starting with "dropped:"/"handled:" need no action
    (openjpa_note_is_info); anything else is something to translate by hand. Keys starting with "logging." only make sense in
    Spring Boot configuration files."""
    v = (value or "").strip()
    low = v.lower()
    if name in _STD:
        return [(_STD[name], value)], None
    if name == "openjpa.jdbc.SynchronizeMappings":
        if low.startswith("buildschema"):
            return [("hibernate.hbm2ddl.auto", "update")], ("handled: hibernate.hbm2ddl.auto=update - like buildSchema it creates "
                                                             "missing tables/columns at startup")
        if low.startswith("validate"):
            return [("hibernate.hbm2ddl.auto", "validate")], None
        if low in ("", "false", "none"):
            return [], "dropped: no schema synchronisation (Hibernate's default)"
        return [], f"SynchronizeMappings={v} has no Hibernate equivalent (hibernate.hbm2ddl.auto: none/validate/update/create)"
    if name == "openjpa.jdbc.DBDictionary":
        m = re.match(r"([\w.$]+)\s*(?:\((.*)\))?\s*$", v, re.S)
        cls = m.group(1) if m else v
        params = dict((a.strip().lower(), b.strip()) for a, _, b in (x.partition("=") for x in re.split(r",\s*", (m.group(2) or "") if m else "")) if a.strip())
        keep = [("hibernate.jdbc.batch_size", params["batchlimit"])] if params.get("batchlimit", "").isdigit() and int(params["batchlimit"]) > 0 else []
        if cls.lower() in _OJ_DICTS or _OJ_DICT_CLASSES.match(cls) or not cls:
            return keep, "dropped: Hibernate detects the database dialect" + (" (batchLimit -> hibernate.jdbc.batch_size)" if keep else "")
        return keep, (f"custom OpenJPA dictionary {cls}: port what it changes to a Hibernate Dialect subclass or a "
                      f"StatementInspector, unless that is done already")
    if name in ("openjpa.DataCache", "openjpa.QueryCache"):
        if low in ("", "false"):
            return [], "dropped: off in Hibernate as well"
        return [], ("dropped: Hibernate runs without a second-level cache, which only costs performance - enable a cache "
                    "provider (hibernate.cache.*) if the database load matters")
    if name == "openjpa.Log":
        sql = re.search(r"(?i)\bSQL\s*=\s*(TRACE|INFO|DEBUG)\b", v)
        keep = [("logging.level.org.hibernate.SQL", "DEBUG")] if sql else []
        return keep, "dropped: logging is configured with logging.level.org.hibernate.*" + (" (SQL logging carried over)" if keep else "")
    if name == "openjpa.LockTimeout" and re.fullmatch(r"-?\d+", v):
        return ([("javax.persistence.lock.timeout", v)], None) if int(v) >= 0 else ([], "dropped: no lock timeout (the default)")
    if name == "openjpa.FetchBatchSize" and re.fullmatch(r"-?\d+", v):
        return ([("hibernate.jdbc.fetch_size", v)], None) if int(v) > 0 else ([], "dropped: driver default fetch size (the default)")
    if name == "openjpa.MaxFetchDepth" and re.fullmatch(r"-?\d+", v):
        return ([("hibernate.max_fetch_depth", v)], None) if int(v) >= 0 else ([], "dropped: unlimited fetch depth")
    if name == "openjpa.LockManager" and low.startswith("pessimistic"):
        return [], ("OpenJPA's pessimistic lock manager locked every row read in a transaction - Hibernate locks only on request: "
                    "use LockModeType.PESSIMISTIC_WRITE (find/query/@Lock) where the code relies on it")
    if name in _OJ_INTERNAL:
        return [], "dropped: " + _OJ_INTERNAL[name]
    if name == "openjpa.InverseManager":
        if low in ("", "false"):
            return [], "dropped: off (the default)"
        return [], ("OpenJPA kept both sides of bidirectional relations consistent (InverseManager) - Hibernate does not: code "
                    "must set both sides (owner and the mappedBy collection)")
    if name == "openjpa.OrphanedKeyAction":
        return [], ("references to missing rows: OpenJPA's OrphanedKeyAction gave null, Hibernate throws EntityNotFoundException "
                    "(see the --missing-refs option)")
    return [], "no automatic mapping - translate by hand"


def _first_tag(block: str, tag: str) -> str:
    m = re.search(rf"<{tag}>([^<]*)</{tag}>", block)
    return m.group(1).strip() if m else ""


def _strip_blocks(text: str, tag: str, should_remove) -> tuple[str, int]:
    rx = re.compile(rf"[ \t]*<{tag}>(?:(?!<{tag}>).)*?</{tag}>[ \t]*\r?\n?", re.S)
    n = 0

    def sub(m):
        nonlocal n
        if should_remove(m.group(0)):
            n += 1
            return ""
        return m.group(0)
    return rx.sub(sub, text), n


def _insert_dependency(text: str, dep_xml: str) -> str:
    spans = [m.span() for m in re.finditer(r"<(dependencyManagement|build|profiles|reporting)>.*?</\1>", text, re.S)]
    cands = [m for m in re.finditer(r"</dependencies>", text) if not any(a <= m.start() < b for a, b in spans)]
    if cands:
        pos = cands[-1].start()
        line_start = text.rfind("\n", 0, pos) + 1
        return text[:line_start] + dep_xml + text[line_start:]
    block = "  <dependencies>\n" + dep_xml + "  </dependencies>\n"
    m = re.search(r"[ \t]*<build>", text) or re.search(r"</project>", text)
    return text[:m.start()] + block + text[m.start():]


STARTER_JPA = ("    <dependency>\n      <groupId>org.springframework.boot</groupId>\n"
               "      <artifactId>spring-boot-starter-data-jpa</artifactId>\n    </dependency>\n")


def openjpa_persistence_xml(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    for f in walk(root):
        if f.name != "persistence.xml":
            continue
        text = read(f) or ""
        if "openjpa" not in text.lower():
            continue
        new = re.sub(r"<provider>\s*org\.apache\.openjpa[^<]*</provider>", f"<provider>{HIBERNATE_PROVIDER}</provider>", text)
        mapped, dropped = [], []

        def sub(m):
            name = m.group("n") or m.group("n2")
            val = m.group("v") if m.group("n") else m.group("v2")
            keep, note = map_openjpa_property(name, val)
            ind = m.group("ind")
            unit_start = new.rfind("<persistence-unit", 0, m.start())
            unit = new[unit_start:new.find("</persistence-unit>", m.start())]
            out = [f'{ind}<property name="{k}" value="{v}"/>' for k, v in keep
                   if not k.startswith("logging.") and not re.search(rf'name\s*=\s*["\']{re.escape(k)}["\']', unit)]
            if not openjpa_note_is_info(note):
                safe = f"{name}={val}".replace("--", "- -")
                out.append(f"{ind}<!-- TODO(spring-migrate): OpenJPA {safe} : {note} -->")
                todo.append(f"{rel(f, root)}: {name}={val}: {note}")
            (mapped if out else dropped).append(name)
            return "\n".join(out) if out else "\x00"
        new = _PROP_RX.sub(sub, new)
        new = re.sub(r"[ \t]*\x00[ \t]*\r?\n?", "", new)
        if new != text:
            write_file(f, new)
            changes.append(f"{rel(f, root)}: provider -> Hibernate" + (f", {len(mapped)} openjpa.* propert(ies) translated" if mapped else "")
                           + (f", dropped (only steered OpenJPA): {', '.join(dropped)}" if dropped else ""))
        if re.search(r'name\s*=\s*["\']openjpa\.', new):
            todo.append(f"{rel(f, root)}: contains openjpa.* properties in a non-standard layout - translate by hand")
    return changes, todo


def _strip_comments(text: str, suffix: str) -> str:
    if suffix in (".properties", ".yml", ".yaml"):
        return re.sub(r"(?m)^[ \t]*[#!].*$", "", text)
    if suffix == ".xml":
        return re.sub(r"(?s)<!--.*?-->", "", text)
    return re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", text)


def _placeholder_users(root: Path, key: str) -> list[str]:
    """Files that read ${key} (properties placeholders, @Value; comments do not count) - such a key is still in use."""
    rx = re.compile(r"\$\{" + re.escape(key) + r"(?=[}:])")
    out = []
    for f in walk(root):
        if f.suffix not in (".properties", ".yml", ".yaml", ".xml", ".java", ".kt", ".groovy") or "/target/" in f.as_posix():
            continue
        t = read(f) or ""
        if "${" + key in t and rx.search(_strip_comments(t, f.suffix)):
            out.append(rel(f, root))
    return out


def openjpa_config_properties(root: Path) -> tuple[list[str], list[str]]:
    """openjpa.* / spring.jpa.properties.openjpa.* in application*.properties|yml - every profile file, so no profile is
    left configuring a provider that is gone. Settings that only steered OpenJPA are removed, translatable ones translated,
    the rest commented out with what to do. A top-level openjpa.* key that is still read as a ${placeholder} stays."""
    changes, todo = [], []
    for f in config_files(root):
        cf = ConfigFile(f)
        hits = [e for e in cf.entries() if re.match(r"(?:spring\.jpa\.properties\.)?openjpa\.", e["key"])]
        if not hits:
            continue
        n, dropped = 0, []
        for e in hits:
            name = re.sub(r"^spring\.jpa\.properties\.", "", e["key"])
            if not e["key"].startswith("spring.") and _placeholder_users(root, e["key"]):
                continue                               # a value source for ${openjpa.X} - not a setting by itself
            keep, note = map_openjpa_property(name, str(e.get("value") or ""))
            if not openjpa_note_is_info(note):
                cf.comment_out(e["key"], f"OpenJPA {name}: {note}")
                todo.append(f"{rel(f, root)}: {name}={e.get('value')}: {note}")
            else:
                cf.remove(e["key"])
                if not keep:
                    dropped.append(name)
            for k, v in keep:
                key = k if k.startswith(("spring.", "logging.")) else "spring.jpa.properties." + k
                if cf.get(key) is None:
                    cf.put(key, v, doc=e.get("doc", 0))
            n += 1
        if cf.save():
            changes.append(f"{rel(f, root)}: {n} openjpa.* propert(ies) translated to Hibernate/JPA"
                           + (f" (dropped, they only steered OpenJPA: {', '.join(dropped)})" if dropped else ""))
    return changes, todo


# A .properties key (with the blanks before it): characters other than = : and blanks, and escapes - a backslash always
# takes the next character, as in Java. The earlier (?:\\.|[^=:\s])+ could also take a backslash alone, so a key full
# of escapes (\u00fc\u00f6...) without a separator made it try every split: 2^n steps.
_PROP_KEY = r"\s*((?:[^=:\s\\]|\\.|\\(?!.))+)"


def _props_logical_entries(text: str):
    """.properties entries with raw offsets: (key, value_start, value_end, line_start) - values may continue over lines."""
    lines = text.split("\n")
    offs, o = [], 0
    for l in lines:
        offs.append(o)
        o += len(l) + 1
    cont = lambda l: (len(l.rstrip("\r")) - len(l.rstrip("\r").rstrip("\\"))) % 2 == 1
    out, i = [], 0
    while i < len(lines):
        st = lines[i].strip()
        if not st or st[0] in "#!":
            i += 1
            continue
        j = i
        while cont(lines[j]) and j + 1 < len(lines):
            j += 1
        m = re.match(_PROP_KEY + r"\s*[=:\s]\s*", lines[i])
        if m:
            out.append((m.group(1), offs[i] + m.end(), offs[j] + len(lines[j].rstrip("\r")), offs[i]))
        i = j + 1
    return out


def _pipe_entries(logical: str):
    """Entries of a pipe-separated map value {a=x|b=y} -> list of (start, end) of each trimmed entry, the separator
    positions, and (open, close) of the braces or None."""
    s, e = 0, len(logical)
    while s < e and logical[s].isspace():
        s += 1
    while e > s and logical[e - 1].isspace():
        e -= 1
    braces = None
    if s < e and logical[s] == "{" and logical[e - 1] == "}":
        braces = (s, e - 1)
        s, e = s + 1, e - 1
    entries, seps, depth, i, cur = [], [], 0, s, s
    while i < e:
        c = logical[i]
        if logical.startswith("${", i):
            depth += 1
            i += 2
            continue
        if c in "(":
            depth += 1
        elif c in ")}" and depth > 0:
            depth -= 1
        elif c == "|" and depth == 0:
            entries.append((cur, i))
            seps.append(i)
            cur = i + 1
        i += 1
    entries.append((cur, e))
    trimmed = []
    for a, b in entries:
        while a < b and logical[a].isspace():
            a += 1
        while b > a and logical[b - 1].isspace():
            b -= 1
        trimmed.append((a, b))
    return trimmed, seps, braces


def _edit_pipe_maps(t: str, decide):
    """Edits the entries of pipe-separated property maps (key={a=x|b=y} or key=a=x|b=y, continued over lines with a
    backslash) in .properties text. decide(prop_key, entry_key, entry_value) -> None keeps the entry, else
    (list of (k, v) replacing it - empty removes it, comment line to put above the property or None).
    -> (new text, [(prop_key, entry_key, "translated"|"removed")])."""
    new, events = t, []
    for key, vs, ve, ls in reversed(_props_logical_entries(t)):
        raw = t[vs:ve]
        if "=" not in raw:
            continue
        logical, pos, i = [], [], 0                  # logical value; logical index -> raw offset (continuations are layout)
        while i < len(raw):
            cm = re.match(r"\\\r?\n[ \t]*", raw[i:])
            if cm:
                i += cm.end()
                continue
            logical.append(raw[i])
            pos.append(i)
            i += 1
        lv = "".join(logical)
        pos.append(len(raw))
        entries, seps, braces = _pipe_entries(lv)
        if not (braces or seps):
            continue
        parsed = [re.match(r"([\w.\-]+)\s*=(.*)$", lv[a:b], re.S) for a, b in entries]
        present = {m.group(1) for m in parsed if m}
        edits, kept_n, notes = [], 0, []
        for (a, b), em in zip(entries, parsed):
            d = decide(key, em.group(1), em.group(2).strip()) if em else None
            if d is None:
                kept_n += 1 if b > a else 0
                continue
            repl, comment = d
            repl = [(k, v) for k, v in repl if k == em.group(1) or k not in present]
            if comment:
                notes.append(comment)
            if repl:
                edits.append((pos[a], pos[b - 1] + 1, "|".join(f"{k}={v}" for k, v in repl)))
                events.append((key, em.group(1), "translated"))
                kept_n += 1
                continue
            events.append((key, em.group(1), "removed"))
            nxt = next((x for x in seps if x >= b), None)
            prv = next((x for x in reversed(seps) if x < a), None)
            if nxt is not None:
                edits.append((pos[a], pos[nxt] + 1, ""))
                seps.remove(nxt)
            elif prv is not None:
                edits.append((pos[prv], pos[b - 1] + 1, ""))
                seps.remove(prv)
            else:
                edits.append((pos[a], pos[b - 1] + 1, ""))
        if not edits:
            continue
        if kept_n == 0:
            val = "{}" if braces else ""
        else:
            val = raw
            for a, b, rep in sorted(edits, reverse=True):
                val = val[:a] + rep + val[b:]
            val = re.sub(r"(?m)^[ \t]*\\\r?\n(?=[ \t]*[|}])", "", val)       # continuation lines left empty
        new = new[:vs] + val + new[ve:]
        if notes:
            ind = re.match(r"[ \t]*", new[ls:]).group(0)
            new = new[:ls] + "".join(f"{ind}{c}\n" for c in notes) + new[ls:]
    return new, events


def openjpa_property_maps(root: Path) -> tuple[list[str], list[str]]:
    """openjpa.* entries inside pipe-separated property maps (jpaPropertyMap.base={openjpa.A=x|openjpa.B=y}, values continued
    over lines) and in Spring XML property maps (<prop key="openjpa.X">, <entry key="openjpa.X" value=".."/>): translated in
    place, entries that only steered OpenJPA removed, untranslatable ones removed with a comment saying what they did.
    An openjpa.* key that only fed such an entry as ${placeholder} is removed with it."""
    changes, todo = [], []
    fed: set[str] = set()
    for f in walk(root):
        if "/target/" in f.as_posix() or "/build/" in f.as_posix():
            continue
        if f.suffix == ".properties":
            t = read(f) or ""
            if "openjpa." not in t:
                continue

            def decide(pk, k, v):
                if not k.startswith("openjpa."):
                    return None
                keep, note = map_openjpa_property(k, v)
                keep = [(a, b) for a, b in keep if not a.startswith("logging.")]
                if openjpa_note_is_info(note):
                    return keep, None
                todo.append(f"{rel(f, root)}: {pk}: {k}={v}: {note}")
                return keep, f"# spring-migrate: removed {k}={v} from {pk}: {note}"
            new, events = _edit_pipe_maps(t, decide)
            if write_if_changed(f, t, new):
                fed.update(re.findall(r"\$\{(openjpa\.[\w.]+)[}:]", t))
                for pk in dict.fromkeys(e[0] for e in events):
                    tr = [e[1] for e in events if e[0] == pk and e[2] == "translated"]
                    rm = [e[1] for e in events if e[0] == pk and e[2] == "removed"]
                    changes.append(f"{rel(f, root)}: {pk}: " + "; ".join(x for x in (
                        f"translated {', '.join(tr)}" if tr else "",
                        f"removed {', '.join(rm)} (only steered OpenJPA, or noted above the key)" if rm else "") if x))
        elif f.suffix == ".xml" and f.name not in ("persistence.xml", "pom.xml"):
            t = read(f) or ""
            if "openjpa." not in t or not re.search(r"<(?:prop|entry)\s+key\s*=", t):
                continue
            done = []

            def xml_sub(m):
                name = m.group("k") or m.group("k2")
                val = m.group("v") if m.group("k2") else (m.group("v2") or "")
                keep, note = map_openjpa_property(name, val.strip())
                keep = [(k, v) for k, v in keep if not k.startswith("logging.")]
                ind = m.group("ind")
                out = []
                for k, v in keep:
                    out.append(f"{ind}<prop key=\"{k}\">{v}</prop>" if m.group(0).lstrip().startswith("<prop")
                               else f"{ind}<entry key=\"{k}\" value=\"{v}\"/>")
                if not openjpa_note_is_info(note):
                    out.append(f"{ind}<!-- spring-migrate: removed {name}={val.strip()}: {note.replace('--', '- -')} -->")
                    todo.append(f"{rel(f, root)}: {name}={val.strip()}: {note}")
                done.append(name)
                return "\n".join(out) if out else "\x00"
            new = re.sub(r"""(?m)^(?P<ind>[ \t]*)(?:<prop\s+key\s*=\s*["'](?P<k>openjpa\.[\w.]+)["']\s*>(?P<v2>[^<]*)</prop\s*>"""
                         r"""|<entry\s+key\s*=\s*["'](?P<k2>openjpa\.[\w.]+)["']\s+value\s*=\s*["'](?P<v>[^"']*)["']\s*/>)[ \t]*$""", xml_sub, t)
            new = re.sub(r"(?m)^[ \t]*\x00[ \t]*\r?\n?", "", new)
            if write_if_changed(f, t, new):
                changes.append(f"{rel(f, root)}: Spring XML JPA properties: {', '.join(done)} translated/removed")
    for key in sorted(k for k in fed if not _placeholder_users(root, k)):
        for f in config_files(root):
            cf = ConfigFile(f)
            val = cf.get(key)
            if val is None:
                continue
            keep, _ = map_openjpa_property(key, str(val))
            cf.remove(key)
            logging_keys = [(k, v) for k, v in keep if k.startswith("logging.") and cf.get(k) is None]
            for k, v in logging_keys:
                cf.put(k, v)
            if cf.save():
                changes.append(f"{rel(f, root)}: removed {key} (it only fed the OpenJPA map entry translated above)"
                               + (f"; {', '.join(f'{k}={v}' for k, v in logging_keys)} carries its logging over" if logging_keys else ""))
    return changes, todo


def openjpa_build_files(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    for f in walk(root):
        text = read(f)
        if not text or "openjpa" not in text.lower():
            continue
        if f.name == "pom.xml":
            new, nd = _strip_blocks(text, "dependency", lambda b: "org.apache.openjpa" in b.split("<exclusions>")[0] and
                                    "<groupId>org.apache.openjpa</groupId>" in b.split("<exclusions>")[0])
            new, npl = _strip_blocks(new, "plugin", lambda b: "openjpa" in _first_tag(b, "artifactId").lower())
            new = re.sub(r"[ \t]*<(?:openjpa\.version|openjpa-version)>[^<]*</[^>]+>[ \t]*\r?\n?", "", new)
            if not (nd or npl):
                if "openjpa" in new.lower():
                    todo.append(f"{rel(f, root)}: mentions openjpa outside a dependency/plugin block - review by hand")
                continue
            if not re.search(r"spring-boot-starter-data-jpa|<artifactId>hibernate-core</artifactId>", new):
                new = _insert_dependency(new, STARTER_JPA)
                changes.append(f"{rel(f, root)}: added spring-boot-starter-data-jpa (Hibernate)")
            write_file(f, new)
            changes.append(f"{rel(f, root)}: removed {nd} OpenJPA dependenc(ies), {npl} plugin(s)")
        elif f.name in ("build.gradle", "build.gradle.kts") or f.suffix in (".gradle", ".kts"):
            lines = text.splitlines()
            kept = [l for l in lines if "openjpa" not in l.lower()]
            if len(kept) != len(lines):
                body = "\n".join(kept) + "\n"
                if "spring-boot-starter-data-jpa" not in body and "hibernate-core" not in body:
                    q = '"' if f.suffix == ".kts" else "'"
                    body = re.sub(r"(dependencies\s*\{[ \t]*\n)", rf"\1    implementation({q}org.springframework.boot:spring-boot-starter-data-jpa{q})\n"
                                  if f.suffix == ".kts" else rf"\1    implementation {q}org.springframework.boot:spring-boot-starter-data-jpa{q}\n", body, count=1)
                    changes.append(f"{rel(f, root)}: added spring-boot-starter-data-jpa")
                write_file(f, body)
                changes.append(f"{rel(f, root)}: removed {len(lines) - len(kept)} OpenJPA line(s)")
    # hibernate exclusions on the JPA starter
    for f in walk(root):
        if f.name != "pom.xml":
            continue
        text = read(f) or ""
        if "data-jpa" not in text or "<exclusion>" not in text:
            continue

        def clean(m):
            b = m.group(0)
            if "data-jpa" not in b:
                return b
            b2, k = _strip_blocks(b, "exclusion", lambda e: re.search(r"<groupId>org\.hibernate(?:\.javax\.persistence)?</groupId>", e) is not None)
            if k:
                b2 = re.sub(r"[ \t]*<exclusions>\s*</exclusions>[ \t]*\r?\n?", "", b2)
            return b2
        new = re.sub(r"<dependency>(?:(?!<dependency>).)*?</dependency>", clean, text, flags=re.S)
        if new != text:
            write_file(f, new)
            changes.append(f"{rel(f, root)}: removed Hibernate exclusions from the JPA starter")
    return changes, todo


def openjpa_spring_adapters(root: Path) -> list[str]:
    changes = []
    for f in walk(root):
        if f.suffix not in (".java", ".kt", ".xml", ".properties", ".yml", ".yaml"):
            continue
        text = read(f)
        if not text or not re.search(r"OpenJpa|PersistenceProviderImpl", text):
            continue
        new = re.sub(r"\bOpenJpaVendorAdapter\b", "HibernateJpaVendorAdapter", text)
        new = re.sub(r"\bOpenJpaDialect\b", "HibernateJpaDialect", new)
        new = new.replace("org.apache.openjpa.persistence.PersistenceProviderImpl", HIBERNATE_PROVIDER)
        if "org.hibernate.jpa.HibernatePersistenceProvider" in new and f.suffix in (".java", ".kt"):
            # simple name left over after the import was rewritten above
            new = re.sub(r"\bPersistenceProviderImpl\b", "HibernatePersistenceProvider", new)
        if new != text:
            write_file(f, new)
            changes.append(f"{rel(f, root)}: OpenJPA provider/adapter -> Hibernate equivalent")
    return changes


def openjpa_naming_defaults(root: Path) -> list[str]:
    """Boot's JPA auto-config applies snake_case naming; OpenJPA-created schemas use the identifiers as written."""
    changes = []
    files = [f for f in walk(root) if f.name in ("application.properties", "application.yml", "application.yaml")
             and "/src/main/resources/" in f.as_posix()]
    if any(re.search(r"physical[-_]?strategy", read(f) or "", re.I) for f in config_files(root)):
        return changes
    seen = set()
    for f in sorted(files, key=lambda x: x.suffix != ".properties"):
        if f.parent in seen:                                       # application.properties next to application.yml: one is enough
            continue
        seen.add(f.parent)
        if f.suffix == ".properties":
            text = read(f) or ""
            add = ("\n# --- added by spring-migrate (OpenJPA -> Hibernate): keep identifiers as written so the existing schema still matches.\n"
                   "# Only affects Spring Boot's JPA auto-configuration. Remove if you want Boot's snake_case defaults.\n"
                   "spring.jpa.hibernate.naming.physical-strategy=org.hibernate.boot.model.naming.PhysicalNamingStrategyStandardImpl\n"
                   "spring.jpa.hibernate.naming.implicit-strategy=org.hibernate.boot.model.naming.ImplicitNamingStrategyJpaCompliantImpl\n")
            write_file(f, text.rstrip("\n") + "\n" + add)
        else:
            c = ConfigFile(f)
            c.put("spring.jpa.hibernate.naming.physical-strategy", "org.hibernate.boot.model.naming.PhysicalNamingStrategyStandardImpl",
                  comment="spring-migrate: keep table and column names as written, like OpenJPA (Boot's default is snake_case)")
            c.put("spring.jpa.hibernate.naming.implicit-strategy", "org.hibernate.boot.model.naming.ImplicitNamingStrategyJpaCompliantImpl")
            if not c.save():
                continue
        changes.append(f"{rel(f, root)}: added identifier-naming defaults (names as written, not snake_case)")
    return changes


def migrate_openjpa(root: Path, semantics: bool = True, missing_refs: str | None = None,
                    compat: str | None = None) -> tuple[list[str], list[str]]:
    settings = original_openjpa_settings(root)         # before the settings are translated away
    c0, t0 = openjpa_property_maps(root)
    c1, t1 = openjpa_persistence_xml(root)
    c2, t2 = openjpa_build_files(root)
    c3 = openjpa_spring_adapters(root)
    c4 = openjpa_naming_defaults(root)
    c5, t5 = openjpa_config_properties(root)
    changes, todo = c0 + c1 + c2 + c3 + c4 + c5, t0 + t1 + t2 + t5
    for fn in (cm_openjpa_api, cm_openjpa_annotations, fix_openjpa_default_names, cm_openjpa_code_props, cm_openjpa_agent, cm_jpql_positional,
               lambda r: cm_pin_generated_ids(r, "openjpa")):
        c, t = fn(root)
        changes += c
        todo += t
    c, t = fix_openjpa_id_blocks(root)
    changes += c
    todo += t
    compat = compat or read_state(root).get("openjpa_compat") or "code"
    for fn in (fix_openjpa_code_leftovers, fix_hibernate_legacy_settings):
        c, t = fn(root)
        changes += c
        todo += t
    if compat != "listeners":
        c, t = fix_early_persists(root)
        changes += c
        todo += t
        c, t = fix_redundant_merges(root)
        changes += c
        todo += t
    if semantics:
        c, t = fix_openjpa_semantics(root, "2.7", missing_refs, compat)   # the OpenJPA stage runs on Boot 2.x / Hibernate 5.6
        changes += c
        todo += t
        c, t = fix_openjpa_query_flush(root, settings)
        changes += c
        todo += t
        c, t = fix_lombok_entity_equals(root)
        changes += c
        todo += t
        c, t = fix_proxy_getclass_lookups(root)
        changes += c
        todo += t
    c, t = fix_native_scalar_queries(root, hibernate5=True)
    changes += c
    todo += t
    c, _ = fix_native_result_casts(root)
    changes += c
    c, t = fix_distinct_order_by(root)
    changes += c
    todo += t
    c, t = fix_query_parameter_types(root, 5)
    changes += c
    todo += t
    c, t = fix_jpql_avg_types(root)
    changes += c
    todo += t
    for fixer in (lambda r: fix_fetch_joins(r, count_queries=True), fix_fetch_join_duplicates, fix_bulk_implicit_joins):
        c, t = fixer(root)
        changes += c
        todo += t
    for fixer in (fix_null_embeddeds, fix_bulk_update_versions, fix_null_query_parameters):
        c, t = fixer(root)
        changes += c
        todo += t
    c, t = fix_entity_json(root, 5, from_openjpa=True)
    changes += c
    todo += t
    return changes, todo


_OPENJPA_MARK = re.compile(r"OpenJpaVendorAdapter|OpenJpaDialect|org\.apache\.openjpa|openjpa\.")
_HIBERNATE_MARK = re.compile(r"HibernateJpaVendorAdapter|HibernateJpaDialect|HibernatePersistenceProvider|\bhibernate\.(?!validator)|"
                             r"spring\.jpa\.hibernate\.")


def jpa_provider_profiles(root: Path) -> dict:
    """Which JPA provider each profile configures: {profile: {provider: [where]}}. 'default' = not profile-gated;
    a negated profile ('!hibernate') is kept as written - it is active whenever that profile is not."""
    out: dict[str, dict] = {}
    def add(profile, provider, where):
        out.setdefault(profile, {}).setdefault(provider, [])
        if where not in out[profile][provider]:
            out[profile][provider].append(where)
    for p in java_sources(root, main_only=True):
        t = re.sub(r"//[^\n]*|/\*.*?\*/", "", read(p) or "", flags=re.S)       # TODO comments the conversion leaves are not config
        if not (_OPENJPA_MARK.search(t) or re.search(r"HibernateJpaVendorAdapter|HibernatePersistenceProvider", t)):
            continue
        cls_prof = re.search(r"@Profile\s*\(\s*(?:value\s*=\s*)?\{?([^)}]*)\}?\s*\)(?=(?:\s*@[\w.]+(?:\([^)]*\))?)*\s*(?:public\s+|final\s+|abstract\s+)*class\b)", t)
        profs = [x.strip().strip('"') for x in cls_prof.group(1).split(",")] if cls_prof else ["default"]
        for prof in profs:
            if re.search(r"OpenJpaVendorAdapter|OpenJpaDialect|org\.apache\.openjpa", t):
                add(prof, "OpenJPA", rel(p, root))
            if re.search(r"HibernateJpaVendorAdapter|HibernatePersistenceProvider|HibernateJpaDialect", t):
                add(prof, "Hibernate", rel(p, root))
    for f in config_files(root, include_test=False):
        m = re.match(r"(?:application|bootstrap)(?:-([\w-]+))?\.", f.name)
        prof = m.group(1) if m and m.group(1) else "default"
        for e in ConfigFile(f).entries():
            k, v = e["key"], str(e.get("value") or "")
            if re.match(r"(?:spring\.jpa\.properties\.)?openjpa\.", k) or "openjpa" in v.lower():
                add(prof, "OpenJPA", rel(f, root))
            elif re.match(r"spring\.jpa\.(?:hibernate\.|properties\.hibernate\.)", k) or "org.hibernate" in v:
                add(prof, "Hibernate", rel(f, root))
    for x in walk(root):
        if x.name == "persistence.xml" and "/src/test/" not in x.as_posix():
            t = re.sub(r"<!--.*?-->", "", read(x) or "", flags=re.S)
            if re.search(r"<provider>\s*org\.apache\.openjpa|name\s*=\s*\"openjpa\.", t):
                add("default", "OpenJPA", rel(x, root))
            elif "org.hibernate" in t:
                add("default", "Hibernate", rel(x, root))
    return out


def render_provider_profiles(prof: dict) -> list[str]:
    if not prof or (set(prof) == {"default"} and len(prof["default"]) == 1):
        return []
    L = ["## JPA provider per profile", "", "| Profile | Provider | Configured in |", "|---|---|---|"]
    for p in sorted(prof, key=lambda x: (x != "default", x)):
        for prov, where in prof[p].items():
            L.append(f"| `{p}` | {prov} | {', '.join(f'`{w}`' for w in where[:4])} |")
    L += ["", "A gradual OpenJPA -> Hibernate migration often gates Hibernate behind an opt-in profile while the default still "
          "runs OpenJPA. The OpenJPA stage converts every profile; review the profile switch afterwards.", ""]
    return L


def check_provider_profiles(root: Path, before: dict) -> list[str]:
    """After the OpenJPA stage: no profile may still select OpenJPA; profile-split provider configs are now redundant."""
    todo = []
    after = jpa_provider_profiles(root)
    for prof, provs in after.items():
        if "OpenJPA" in provs:
            todo.append(f"BLOCKING: profile `{prof}` still configures OpenJPA ({', '.join(provs['OpenJPA'][:3])}) - at runtime that "
                        f"profile would run without a JPA provider (entities 'not managed'); convert or remove that configuration")
    split = {p for p, provs in before.items() if p != "default" and provs}
    if split and any("OpenJPA" in v for v in before.values()) and any("Hibernate" in v for v in before.values()):
        where = "; ".join(f"`{p}`: {', '.join(sorted(before[p]))}" for p in sorted(split))
        todo.append(f"the project switched JPA providers by profile ({where}). After the OpenJPA stage every profile runs Hibernate: "
                    f"merge the profile-gated JPA configurations (entity scan, datasource, properties may differ) and drop the switch")
    return todo


# ---- OpenJPA persist semantics on Hibernate -----------------------------------------------------------------------------
# OpenJPA writes a persisted entity with the values it has at flush time, and writes nothing for an entity persisted and
# removed again before the flush. Hibernate captures the values at persist() (INSERT with those, then an UPDATE) and
# checks @Column(nullable=false) right in persist(). Two listeners and hibernate.check_nullability=false restore OpenJPA's
# behaviour; verified against OpenJPA 3.2 and Hibernate 5.6 / 6.6 / 7.4 (one INSERT, no UPDATE; nothing for persist+remove).
SEMANTICS_MARKER = "Generated by spring-migrate (OpenJPA persist semantics)"
SEMANTICS_SERVICE = "META-INF/services/org.hibernate.integrator.spi.Integrator"

_SEM_LISTENER = '''package {pkg};

import java.util.Collections;
import java.util.IdentityHashMap;
import java.util.Set;
import org.hibernate.engine.spi.EntityEntry;
import org.hibernate.engine.spi.SessionFactoryImplementor;
import org.hibernate.engine.spi.Status;
import org.hibernate.event.spi.FlushEntityEvent;
import org.hibernate.event.spi.FlushEntityEventListener;
import org.hibernate.event.spi.PreDeleteEvent;
import org.hibernate.event.spi.PreDeleteEventListener;
import org.hibernate.event.spi.PreInsertEvent;
import org.hibernate.event.spi.PreInsertEventListener;
import org.hibernate.persister.entity.EntityPersister;
import org.hibernate.type.CollectionType;
import org.hibernate.type.Type;

/**
 * {marker} - Hibernate {variant}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>OpenJPA semantics for persist():
 * <ul>
 * <li>an entity persisted but not yet inserted is written with the values it has at flush time, in one INSERT
 * (Hibernate captures the values at persist() time, inserts those and follows with an UPDATE);</li>
 * <li>an entity persisted and removed again before the flush is never written (Hibernate would INSERT and DELETE it).</li>
 * </ul>
 * Entities that are already in the database are not touched. Requires hibernate.check_nullability=false
 * (hibernate.properties), otherwise Hibernate rejects the not yet filled entity in persist() already.
 */
public class OpenJpaInsertStateListener implements FlushEntityEventListener, PreInsertEventListener, PreDeleteEventListener {{

    /** Entities whose INSERT was skipped because they were removed before the flush: their DELETE is skipped too. */
    private final Set<Object> neverInserted = Collections.synchronizedSet(Collections.newSetFromMap(new IdentityHashMap<>()));

    private static final java.util.concurrent.atomic.AtomicBoolean FIRST_INSERT = new java.util.concurrent.atomic.AtomicBoolean();

    private static final Set<String> KEPT_REFERENCE_LOGGED = Collections.synchronizedSet(new java.util.HashSet<>());

    /** Before Hibernate's dirty check: the pending insert's state becomes the entity's current state (no extra UPDATE). */
    @Override
    public void onFlushEntity(FlushEntityEvent event) {{
        EntityEntry entry = event.getEntityEntry();
        if (entry != null && entry.getStatus() == Status.DELETED) {{
            keepReferencesOnDelete(entry);
            return;
        }}
        if (entry == null || entry.isExistsInDatabase() || entry.getStatus() != Status.MANAGED || entry.getLoadedState() == null) {{
            return;
        }}
        refresh(entry.getPersister(), event.getEntity(), entry.getLoadedState(), {flush_factory}, true);
    }}

    /** The INSERT carries the current values - or does not happen if the entity was removed before the flush. */
    @Override
    public boolean onPreInsert(PreInsertEvent event) {{
        EntityEntry entry = event.getSession().{pc}().getEntry(event.getEntity());
        if (entry != null && (entry.getStatus() == Status.DELETED || entry.getStatus() == Status.GONE)) {{
            neverInserted.add(event.getEntity());
            return true; // veto: persisted and removed within the same flush
        }}
        refresh(event.getPersister(), event.getEntity(), event.getState(), {insert_factory}, false);
        if (FIRST_INSERT.compareAndSet(false, true)) {{
            java.util.logging.Logger.getLogger(OpenJpaInsertStateListener.class.getName()).info(
                    "OpenJPA persist semantics: first INSERT handled (" + event.getPersister().getEntityName() + ")");
        }}
        return false;
    }}

    /** No DELETE for a row whose INSERT was vetoed. */
    @Override
    public boolean onPreDelete(PreDeleteEvent event) {{
        return neverInserted.remove(event.getEntity());
    }}

    /**
     * Hibernate deletes in the order of the remove() calls. If an entity was removed before an entity that references it,
     * Hibernate first UPDATEs that reference to NULL in the referencing row (to satisfy a foreign key it assumes); OpenJPA
     * wrote no UPDATE and just deleted both rows. For NOT NULL references that UPDATE can only fail, so the reference is
     * kept: no UPDATE, only the DELETEs. Nullable references keep Hibernate's behaviour.
     */
    private static void keepReferencesOnDelete(EntityEntry entry) {{
        Object[] loaded = entry.getLoadedState();
        Object[] deleted = entry.getDeletedState();
        if (loaded == null || deleted == null) {{
            return;
        }}
        EntityPersister persister = entry.getPersister();
        Type[] types = persister.getPropertyTypes();
        boolean[] nullable = persister.getPropertyNullability();
        for (int i = 0; i < types.length && i < loaded.length && i < deleted.length; i++) {{
            if (types[i].isEntityType() && !nullable[i] && loaded[i] != null && deleted[i] == null) {{
                deleted[i] = loaded[i];
                if (KEPT_REFERENCE_LOGGED.add(persister.getEntityName() + "." + persister.getPropertyNames()[i])) {{
                    java.util.logging.Logger.getLogger(OpenJpaInsertStateListener.class.getName()).info(
                            "OpenJPA semantics: " + persister.getEntityName() + "." + persister.getPropertyNames()[i]
                            + " references an entity removed earlier in the same transaction - deleted without first "
                            + "updating the NOT NULL reference to NULL (as OpenJPA did)");
                }}
            }}
        }}
    }}

    private static void refresh(EntityPersister persister, Object entity, Object[] state, SessionFactoryImplementor factory,
            boolean copy) {{
        Object[] current = persister.{values}(entity);
        Type[] types = persister.getPropertyTypes();
        for (int i = 0; i < state.length && i < current.length; i++) {{
            if (types[i] instanceof CollectionType) {{
                continue; // collections are written by their own actions
            }}
            state[i] = copy ? types[i].deepCopy(current[i], factory) : current[i];
        }}
    }}
}}
'''

_SEM_DELETE_REFS = '''package {pkg};

import java.util.Collections;
import java.util.HashSet;
import java.util.Set;
import java.util.logging.Logger;
import org.hibernate.engine.spi.EntityEntry;
import org.hibernate.engine.spi.Status;
import org.hibernate.event.spi.FlushEntityEvent;
import org.hibernate.event.spi.FlushEntityEventListener;
import org.hibernate.persister.entity.EntityPersister;
import org.hibernate.type.Type;

/**
 * {marker} - Hibernate {variant}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>Deleting an entity whose NOT NULL reference points to an entity removed earlier in the same flush: Hibernate first
 * UPDATEs that reference to NULL (for a foreign key it assumes) and then deletes; with no foreign key in the database that
 * UPDATE only violates NOT NULL. OpenJPA just deleted both rows - so the reference is kept and only the DELETEs run.
 * Nullable references keep Hibernate's behaviour. Registered by OpenJpaSemanticsIntegrator.
 */
public class OpenJpaDeleteReferencesListener implements FlushEntityEventListener {{

    private static final Set<String> LOGGED = Collections.synchronizedSet(new HashSet<>());

    @Override
    public void onFlushEntity(FlushEntityEvent event) {{
        EntityEntry entry = event.getEntityEntry();
        if (entry == null || entry.getStatus() != Status.DELETED || entry.getLoadedState() == null || entry.getDeletedState() == null) {{
            return;
        }}
        Object[] loaded = entry.getLoadedState();
        Object[] deleted = entry.getDeletedState();
        EntityPersister persister = entry.getPersister();
        Type[] types = persister.getPropertyTypes();
        boolean[] nullable = persister.getPropertyNullability();
        for (int i = 0; i < types.length && i < loaded.length && i < deleted.length; i++) {{
            if (types[i].isEntityType() && !nullable[i] && loaded[i] != null && deleted[i] == null) {{
                deleted[i] = loaded[i];
                if (LOGGED.add(persister.getEntityName() + "." + persister.getPropertyNames()[i])) {{
                    Logger.getLogger(OpenJpaDeleteReferencesListener.class.getName()).info(persister.getEntityName() + "."
                            + persister.getPropertyNames()[i] + " references an entity removed earlier in the same flush - "
                            + "deleted without first updating the NOT NULL reference to NULL");
                }}
            }}
        }}
    }}
}}
'''

_SEM_INTEGRATOR = '''package {pkg};

import java.net.URL;
import java.util.ArrayList;
import java.util.List;
import org.hibernate.SessionFactory;
import org.hibernate.SessionFactoryObserver;
import org.hibernate.boot.Metadata;
{boot_import}import org.hibernate.engine.spi.SessionFactoryImplementor;
import org.hibernate.event.internal.DefaultMergeEventListener;
import org.hibernate.event.service.spi.EventListenerRegistry;
import org.hibernate.event.spi.EventType;
import org.hibernate.event.spi.MergeEventListener;
import org.hibernate.integrator.spi.Integrator;
import org.hibernate.service.spi.SessionFactoryServiceRegistry;

/**
 * {marker} - Hibernate {variant}. spring-migrate keeps this file up to date (also without this line).
 * Registers {{@link OpenJpaInsertStateListener}}; found through {service}.
 * Also switches off Hibernate's own not-null check in persist() (hibernate.check_nullability): OpenJPA let the
 * database check NOT NULL at INSERT time. Done here so that no other configuration source can turn it back on.
 * And makes every entity "dynamic-update" (like @DynamicUpdate): an UPDATE writes only the changed columns, as OpenJPA
 * did. Hibernate otherwise writes all columns and overwrites what another statement (JPQL/native bulk update, another
 * transaction) changed in the meantime with the entity's stale values.
 */
public class OpenJpaSemanticsIntegrator implements Integrator {{

    private static final java.util.logging.Logger LOG = java.util.logging.Logger.getLogger(OpenJpaSemanticsIntegrator.class.getName());

    @Override
    public void integrate({integrate_params}) {{
        boolean configured = sessionFactory.getSessionFactoryOptions().isCheckNullability();
        sessionFactory.getSessionFactoryOptions().setCheckNullability(false);
        int dynamicUpdate = 0;
        for (org.hibernate.mapping.PersistentClass entity : metadata.getEntityBindings()) {{
            if (!entity.useDynamicUpdate()) {{
                entity.setDynamicUpdate(true);
                dynamicUpdate++;
            }}
        }}
        LOG.info("OpenJPA update semantics: UPDATE writes only changed columns (dynamic-update switched on for "
                + dynamicUpdate + " entities)");
{not_found_call}        URL properties = OpenJpaSemanticsIntegrator.class.getClassLoader().getResource("hibernate.properties");
        LOG.info("OpenJPA persist semantics active (values set after persist() go into the INSERT; "
                + "hibernate.check_nullability was " + configured + ", now false; org.hibernate.flushMode="
                + sessionFactory.getProperties().get("org.hibernate.flushMode") + "; hibernate.properties: " + properties + ")");
        EventListenerRegistry registry = {registry};
        OpenJpaInsertStateListener listener = new OpenJpaInsertStateListener();
        registry.prependListeners(EventType.FLUSH_ENTITY, listener);
        registry.prependListeners(EventType.PRE_INSERT, listener);
        registry.prependListeners(EventType.PRE_DELETE, listener);
        // after ALL integrators ran: another one may have replaced the listener groups (setListeners) - re-check
        sessionFactory.addObserver(new SessionFactoryObserver() {{
            @Override
            public void sessionFactoryCreated(SessionFactory factory) {{
                ensure(registry, EventType.FLUSH_ENTITY, listener);
                ensure(registry, EventType.PRE_INSERT, listener);
                ensure(registry, EventType.PRE_DELETE, listener);
                replaceDefaultMerge(registry);
                replaceDefaultPersist(registry);
                replaceDefaultLoad(registry);
                LOG.info("OpenJPA persist semantics: listeners FLUSH_ENTITY=" + names(registry, EventType.FLUSH_ENTITY)
                        + " PRE_INSERT=" + names(registry, EventType.PRE_INSERT) + " PRE_DELETE=" + names(registry, EventType.PRE_DELETE)
                        + " MERGE=" + names(registry, EventType.MERGE) + " PERSIST=" + names(registry, EventType.PERSIST)
                        + " PERSIST_ONFLUSH=" + names(registry, EventType.PERSIST_ONFLUSH) + " LOAD=" + names(registry, EventType.LOAD));
            }}
        }});
    }}

    private static <T> void ensure(EventListenerRegistry registry, EventType<T> type, T listener) {{
        for (T present : registry.getEventListenerGroup(type).listeners()) {{
            if (present == listener) {{
                return;
            }}
        }}
        LOG.warning("OpenJPA persist semantics: another integrator replaced the " + type + " listeners "
                + names(registry, type) + " - registering OpenJpaInsertStateListener again");
        registry.prependListeners(type, listener);
    }}

    /** merge() of managed entities like OpenJPA: Hibernate's default merge listener is swapped, others are kept. */
    private static void replaceDefaultMerge(EventListenerRegistry registry) {{
        List<MergeEventListener> listeners = new ArrayList<>();
        boolean replaced = false;
        for (MergeEventListener present : registry.getEventListenerGroup(EventType.MERGE).listeners()) {{
            if (present.getClass() == DefaultMergeEventListener.class) {{
                listeners.add(new OpenJpaMergeEventListener());
                replaced = true;
            }} else {{
                listeners.add(present);
            }}
        }}
        if (replaced) {{
            registry.setListeners(EventType.MERGE, listeners.toArray(new MergeEventListener[0]));
        }} else if (!names(registry, EventType.MERGE).contains("OpenJpaMergeEventListener")) {{
            LOG.warning("OpenJPA persist semantics: MERGE listeners " + names(registry, EventType.MERGE)
                    + " are customized - merge() of managed entities keeps Hibernate's behaviour (collections are rebuilt)");
        }}
    }}

    /**
     * A reference to a missing row resolves to an object this session already holds for that id (OpenJPA identity map):
     * OpenJpaLoadEventListener goes in front of whatever LOAD listeners are registered and calls them for every other load.
     */
    private static void replaceDefaultLoad(EventListenerRegistry registry) {{
        List<org.hibernate.event.spi.LoadEventListener> present = new ArrayList<>();
        for (org.hibernate.event.spi.LoadEventListener l : registry.getEventListenerGroup(EventType.LOAD).listeners()) {{
            if (l instanceof OpenJpaLoadEventListener) {{
                return;
            }}
            present.add(l);
        }}
        registry.setListeners(EventType.LOAD,
                new OpenJpaLoadEventListener(present.toArray(new org.hibernate.event.spi.LoadEventListener[0])));
        List<String> wrapped = new ArrayList<>();
        for (Object l : present) {{
            wrapped.add(l.getClass().getName());
        }}
        LOG.info("OpenJPA identity map: LOAD listeners " + wrapped + " now run behind OpenJpaLoadEventListener");
    }}

    private static void replaceDefaultPersist(EventListenerRegistry registry) {{
        for (EventType<org.hibernate.event.spi.PersistEventListener> type : java.util.Arrays.asList(EventType.PERSIST, EventType.PERSIST_ONFLUSH)) {{
            List<org.hibernate.event.spi.PersistEventListener> listeners = new ArrayList<>();
            boolean replaced = false;
            for (org.hibernate.event.spi.PersistEventListener present : registry.getEventListenerGroup(type).listeners()) {{
                if (present.getClass() == org.hibernate.event.internal.DefaultPersistEventListener.class) {{
                    listeners.add(new OpenJpaPersistEventListener());
                    replaced = true;
                }} else if (present.getClass() == org.hibernate.event.internal.DefaultPersistOnFlushEventListener.class) {{
                    listeners.add(new OpenJpaPersistEventListener.OnFlush());
                    replaced = true;
                }} else {{
                    listeners.add(present);
                }}
            }}
            if (replaced) {{
                registry.setListeners(type, listeners.toArray(new org.hibernate.event.spi.PersistEventListener[0]));
            }} else if (!names(registry, type).toString().contains("OpenJpaPersistEventListener")) {{
                LOG.warning("OpenJPA persist semantics: " + type + " listeners " + names(registry, type)
                        + " are customized - a persist cascade onto a detached entity keeps Hibernate's behaviour (exception)");
            }}
        }}
    }}

{not_found_method}    private static <T> List<String> names(EventListenerRegistry registry, EventType<T> type) {{
        List<String> out = new ArrayList<>();
        for (T present : registry.getEventListenerGroup(type).listeners()) {{
            out.add(present.getClass().getSimpleName());
        }}
        return out;
    }}

    @Override
    public void disintegrate(SessionFactoryImplementor sessionFactory, SessionFactoryServiceRegistry serviceRegistry) {{
    }}
}}
'''


_SEM_MERGE = '''package {pkg};

import org.hibernate.event.internal.DefaultMergeEventListener;
import org.hibernate.event.spi.EventSource;
import org.hibernate.event.spi.MergeEvent;
import org.hibernate.persister.entity.EntityPersister;

/**
 * {marker} - Hibernate {variant}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>merge() of an entity that is already managed in this session: as the JPA specification says and OpenJPA did, the
 * entity itself is left alone and only the merge cascade runs. Hibernate additionally copies the entity onto itself,
 * which clears and refills its collections - a loop over such a collection then fails with a
 * ConcurrentModificationException (e.g. saveAndFlush(master) inside {{@code for (ExtKey ek : slave.getExtKeys())}}).
 * New (or detached) objects the cascade reached are swapped, in place, for the managed copy merge() made of them - like
 * OpenJPA and Hibernate's own merge, otherwise the original would be inserted a second time at flush. List elements are
 * replaced with set(), which does not disturb a running loop over the list.
 * Replaces Hibernate's DefaultMergeEventListener (registered by OpenJpaSemanticsIntegrator).
 */
public class OpenJpaMergeEventListener extends DefaultMergeEventListener {{

    /**
     * Several copies of the same row in one merge (e.g. a detached parent whose child points to another detached copy of
     * it): OpenJPA merged them, Hibernate throws "Multiple representations of the same entity ... are being merged".
     * Same as hibernate.event.merge.entity_copy_observer=allow, but independent of the configuration.
     */
    private static final org.hibernate.event.spi.EntityCopyObserver ALLOW_COPIES = new org.hibernate.event.spi.EntityCopyObserver() {{
        @Override
        public void entityCopyDetected(Object managedEntity, Object mergeEntity1, Object mergeEntity2, EventSource session) {{
        }}

        @Override
        public void topLevelMergeComplete(EventSource session) {{
        }}

        @Override
        public void clear() {{
        }}
    }};

    @Override
    public void onMerge(MergeEvent event) {{
        {ctx_class} context = new {ctx_class}(event.getSession(), ALLOW_COPIES);
        try {{
            onMerge(event, context);
        }} finally {{
            context.clear();
        }}
    }}

    @Override
    protected void entityIsPersistent(MergeEvent event, {ctx_type} copyCache) {{
        Object entity = event.getEntity();
        EventSource source = event.getSession();
        EntityPersister persister = source.getEntityPersister(event.getEntityName(), entity);
        {ctx_put}.put(entity, entity, true);
        cascadeOnMerge(source, persister, entity, copyCache);
        useMergedCopies(source, persister, entity, copyCache);
        event.setResult(entity);
    }}

    @SuppressWarnings({{"unchecked", "rawtypes"}})
    private static void useMergedCopies(EventSource source, EntityPersister persister, Object entity, java.util.Map copies) {{
        org.hibernate.type.Type[] types = persister.getPropertyTypes();
        Object[] values = persister.getPropertyValues(entity);
        boolean changed = false;
        for (int i = 0; i < types.length; i++) {{
            Object value = values[i];
            if (value == null) {{
                continue;
            }}
            if (types[i].isEntityType()) {{
                Object copy = copies.get(value);
                if (copy != null && copy != value) {{
                    values[i] = copy;
                    changed = true;
                }}
            }} else if (types[i].isCollectionType()) {{
                if (org.hibernate.Hibernate.isInitialized(value)) {{
                    replaceElements(value, copies);
                }} else {{
                    // not loaded: only queued add()s - Hibernate's own merge swaps those, without loading the collection
                    types[i].replace(value, value, source, entity, copies);
                }}
            }}
        }}
        if (changed) {{
            persister.setPropertyValues(entity, values);
        }}
    }}

    @SuppressWarnings({{"unchecked", "rawtypes"}})
    private static void replaceElements(Object collection, java.util.Map copies) {{
        if (collection instanceof java.util.List) {{
            java.util.List list = (java.util.List) collection;
            for (int i = 0; i < list.size(); i++) {{
                Object element = list.get(i);
                Object copy = element == null ? null : copies.get(element);
                if (copy != null && copy != element) {{
                    list.set(i, copy);
                }}
            }}
        }} else if (collection instanceof java.util.Collection) {{
            java.util.Collection c = (java.util.Collection) collection;
            java.util.List<Object[]> swaps = new java.util.ArrayList<>();
            for (Object element : c) {{
                Object copy = element == null ? null : copies.get(element);
                if (copy != null && copy != element) {{
                    swaps.add(new Object[] {{element, copy}});
                }}
            }}
            for (Object[] swap : swaps) {{
                c.remove(swap[0]);
                c.add(swap[1]);
            }}
        }} else if (collection instanceof java.util.Map) {{
            for (java.util.Map.Entry e : (java.util.Set<java.util.Map.Entry>) ((java.util.Map) collection).entrySet()) {{
                Object copy = e.getValue() == null ? null : copies.get(e.getValue());
                if (copy != null && copy != e.getValue()) {{
                    e.setValue(copy);
                }}
            }}
        }}
    }}
}}
'''

# --openjpa-missing-references null: a reference to a row that does not exist reads as null, like OpenJPA (Hibernate:
# EntityNotFoundException on first access). Hibernate's not-found=ignore on every to-one reference; it has to check the row
# when the owner is loaded, so these references are no longer lazy.
_NOT_FOUND_CALL = """        // --openjpa-missing-references null: a reference to a missing row reads as null, like OpenJPA (not lazy any more)
        int notFound = 0;
        for (org.hibernate.mapping.PersistentClass entity : metadata.getEntityBindings()) {{
{loop}
        }}
        LOG.info("OpenJPA reference semantics: a reference to a missing row reads as null (not-found=ignore on "
                + notFound + " references; they are loaded together with their owner)");
"""
_NOT_FOUND_LOOP = {
    True: "            notFound += ignoreNotFound(entity.getPropertyIterator());",
    False: ("            notFound += ignoreNotFound(entity.getProperties());\n"
            "            for (org.hibernate.mapping.Join join : entity.getJoins()) {{\n"
            "                notFound += ignoreNotFound(join.getProperties());\n"
            "            }}"),
}
_NOT_FOUND_METHOD = {
    True: """    private static int ignoreNotFound(java.util.Iterator<?> properties) {{
        int n = 0;
        while (properties.hasNext()) {{
            org.hibernate.mapping.Value value = ((org.hibernate.mapping.Property) properties.next()).getValue();
            if (value instanceof org.hibernate.mapping.ManyToOne && !((org.hibernate.mapping.ManyToOne) value).isIgnoreNotFound()) {{
                ((org.hibernate.mapping.ManyToOne) value).setIgnoreNotFound(true);
                n++;
            }} else if (value instanceof org.hibernate.mapping.Component) {{
                n += ignoreNotFound(((org.hibernate.mapping.Component) value).getPropertyIterator());
            }}
        }}
        return n;
    }}

""",
    False: """    private static int ignoreNotFound(java.util.List<org.hibernate.mapping.Property> properties) {{
        int n = 0;
        for (org.hibernate.mapping.Property property : properties) {{
            org.hibernate.mapping.Value value = property.getValue();
            if (value instanceof org.hibernate.mapping.ManyToOne && !((org.hibernate.mapping.ManyToOne) value).isIgnoreNotFound()) {{
                ((org.hibernate.mapping.ManyToOne) value).setIgnoreNotFound(true);
                n++;
            }} else if (value instanceof org.hibernate.mapping.Component) {{
                n += ignoreNotFound(((org.hibernate.mapping.Component) value).getProperties());
            }}
        }}
        return n;
    }}

""",
}
MISSING_REFS_MARK = "--openjpa-missing-references null"

_SEM_LOAD = '''package {pkg};

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import org.hibernate.event.internal.DefaultLoadEventListener;
import org.hibernate.event.spi.EventSource;
import org.hibernate.event.spi.LoadEvent;
import org.hibernate.event.spi.LoadEventListener;
import org.hibernate.persister.entity.EntityPersister;

/**
 * {marker} - Hibernate {variant}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>A reference that may point to a missing row (not-found=ignore, e.g. --openjpa-missing-references null) is resolved
 * like OpenJPA did: when this session already holds an object for that id - typically a placeholder from
 * getReference(..., fakeId) - that object is used, without asking the database. Hibernate would check the row and read
 * null. Every other load goes to the LOAD listeners that were registered before (Hibernate's or a library's own):
 * OpenJpaSemanticsIntegrator puts this class in front of them, whatever they are.
 */
public class OpenJpaLoadEventListener implements LoadEventListener {{

    private final List<LoadEventListener> delegates;

    public OpenJpaLoadEventListener(LoadEventListener... delegates) {{
        this.delegates = delegates.length == 0
                ? Arrays.<LoadEventListener>asList(new DefaultLoadEventListener())
                : new ArrayList<>(Arrays.asList(delegates));
    }}

    public List<LoadEventListener> getDelegates() {{
        return delegates;
    }}

    @Override
    public void onLoad(LoadEvent event, LoadEventListener.LoadType loadType) {{
        if (loadType == LoadEventListener.INTERNAL_LOAD_NULLABLE && event.getEntityId() != null) {{
            EventSource source = event.getSession();
            EntityPersister persister = {persister};
            Object proxy = source.{pc}().getProxy(source.generateEntityKey(event.getEntityId(), persister));
            if (proxy != null) {{
                event.setResult(proxy);
                return;
            }}
        }}
        for (LoadEventListener delegate : delegates) {{
            delegate.onLoad(event, loadType);
        }}
    }}
}}
'''

_SEM_PERSIST = '''package {pkg};

import org.hibernate.engine.internal.ForeignKeys;
import org.hibernate.event.internal.DefaultPersistEventListener;
import org.hibernate.event.internal.DefaultPersistOnFlushEventListener;
import org.hibernate.event.spi.EventSource;
import org.hibernate.event.spi.PersistEvent;
import org.hibernate.persister.entity.EntityPersister;
import org.hibernate.proxy.HibernateProxy;

/**
 * {marker} - Hibernate {variant}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>A persist() CASCADE (cascade = PERSIST/ALL, at persist() or at flush) that reaches an entity which is already in the
 * database but not in this session (detached): OpenJPA kept it as a plain reference, Hibernate throws
 * "detached entity passed to persist". persist() called directly on a detached entity still fails, as with OpenJPA.
 * Replaces Hibernate's DefaultPersistEventListener / DefaultPersistOnFlushEventListener (OpenJpaSemanticsIntegrator).
 */
public class OpenJpaPersistEventListener extends DefaultPersistEventListener {{

    private static final ThreadLocal<java.util.ArrayDeque<Object>> ROOTS = ThreadLocal.withInitial(java.util.ArrayDeque::new);

    @Override
    public void onPersist(PersistEvent event) {{
        ROOTS.get().push(event.getObject());
        try {{
            super.onPersist(event);
        }} finally {{
            ROOTS.get().pop();
        }}
    }}

    @Override
    public void onPersist(PersistEvent event, {ctx_type} createCache) {{
        if (event.getObject() != ROOTS.get().peek() && isDetached(event)) {{
            return;
        }}
        super.onPersist(event, createCache);
    }}

    /** The flush-time cascade (PERSIST_ONFLUSH): every entity it reaches is reached by a cascade. */
    public static class OnFlush extends DefaultPersistOnFlushEventListener {{

        @Override
        public void onPersist(PersistEvent event, {ctx_type} createCache) {{
            if (isDetached(event)) {{
                return;
            }}
            super.onPersist(event, createCache);
        }}
    }}

    static boolean isDetached(PersistEvent event) {{
        Object entity = event.getObject();
        if (entity == null || entity instanceof HibernateProxy) {{
            return false;
        }}
        EventSource source = event.getSession();
        if (source.{pc}().getEntry(entity) != null) {{
            return false;
        }}
        EntityPersister persister = source.getEntityPersister(event.getEntityName(), entity);
        if (persister.getIdentifier(entity, source) == null) {{
            return false;
        }}
        // Hibernate's own check: unsaved-value / version, or a lookup in the database when it cannot tell
        return !ForeignKeys.isTransient(persister.getEntityName(), entity, null, source);
    }}
}}
'''

_SEM_RESOLVER = '''package {pkg};

import java.lang.annotation.ElementType;
import {ns}.persistence.Persistence;
import {ns}.validation.Path;
import {ns}.validation.TraversableResolver;
import org.hibernate.proxy.HibernateProxy;

/**
 * {marker}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>Bean Validation must not read the fields of a Hibernate proxy: they are always null (the data lives in the proxy's
 * implementation), so @NotNull on them fails although the entity is valid ("typIntRechtsform.idRf = null").
 * OpenJPA had no proxies. Otherwise like Hibernate Validator's default JPA resolver: properties that are not loaded
 * are not validated. Registered in META-INF/validation.xml.
 */
public class HibernateProxyAwareTraversableResolver implements TraversableResolver {{

    @Override
    public boolean isReachable(Object traversableObject, Path.Node traversableProperty, Class<?> rootBeanType,
            Path pathToTraversableObject, ElementType elementType) {{
        if (traversableObject == null) {{
            return true;
        }}
        if (traversableObject instanceof HibernateProxy) {{
            return false;
        }}
        return Persistence.getPersistenceUtil().isLoaded(traversableObject, traversableProperty.getName());
    }}

    @Override
    public boolean isCascadable(Object traversableObject, Path.Node traversableProperty, Class<?> rootBeanType,
            Path pathToTraversableObject, ElementType elementType) {{
        return true;
    }}
}}
'''

_VALIDATION_XML = {
    "javax": ('<validation-config xmlns="http://xmlns.jcp.org/xml/ns/validation/configuration"\n'
              '                   xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"\n'
              '                   xsi:schemaLocation="http://xmlns.jcp.org/xml/ns/validation/configuration '
              'http://xmlns.jcp.org/xml/ns/validation/configuration/validation-configuration-2.0.xsd"\n'
              '                   version="2.0">'),
    "jakarta": ('<validation-config xmlns="https://jakarta.ee/xml/ns/validation/configuration"\n'
                '                   xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"\n'
                '                   xsi:schemaLocation="https://jakarta.ee/xml/ns/validation/configuration '
                'https://jakarta.ee/xml/ns/validation/validation-configuration-3.0.xsd"\n'
                '                   version="3.0">'),
}


# --------------------------------------------------------------------------- #
# Generated Java: imports instead of fully qualified names; files the tool owns by name, with or without the marker
# --------------------------------------------------------------------------- #
_FQN_RX = re.compile(r"(?<![\w.])((?:java|javax|jakarta|org|com)\.(?:[a-z_]\w*\.)+)([A-Z]\w*)")


def _java_segments(body: str):
    """(is_code, text) pieces of Java source: comments and string/char literals are not code."""
    i, n, start = 0, len(body), 0
    while i < n:
        c = body[i]
        two = body[i:i + 2]
        end = None
        if two == "//":
            end = body.find("\n", i)
            end = n if end < 0 else end
        elif two == "/*":
            end = body.find("*/", i + 2)
            end = n if end < 0 else end + 2
        elif c in "\"'":
            j = i + 1
            while j < n and body[j] != c:
                j += 2 if body[j] == "\\" else 1
            end = min(j + 1, n)
        if end is None:
            i += 1
            continue
        if i > start:
            yield True, body[start:i]
        yield False, body[i:end]
        i = start = end
    if start < n:
        yield True, body[start:]


def organize_imports(java: str) -> str:
    """Fully qualified class names in the code (not in comments/strings) -> imports at the top of the file."""
    m = re.search(r"^\s*package\s+([\w.]+)\s*;[ \t]*\n", java, re.M)
    if not m:
        return java
    pkg = m.group(1)
    head_end = m.end()
    imports = re.findall(r"^\s*import\s+([\w.]+)\s*;[ \t]*\n", java[head_end:], re.M)
    body = re.sub(r"^\s*import\s+[\w.]+\s*;[ \t]*\n", "", java[head_end:], flags=re.M)
    by_simple = {i.rsplit(".", 1)[1]: i for i in imports}
    declared = set(re.findall(r"\b(?:class|interface|enum|record)\s+(\w+)", body))

    def sub(mt):
        fqn, simple = mt.group(1) + mt.group(2), mt.group(2)
        if mt.group(1) == "java.lang.":
            return simple if simple not in by_simple and simple not in declared else mt.group(0)
        if mt.group(1)[:-1] == pkg:
            return simple
        if simple in declared or by_simple.get(simple, fqn) != fqn:
            return mt.group(0)                     # another class with that name: keep the qualified name
        by_simple[simple] = fqn
        return simple

    body = "".join(_FQN_RX.sub(sub, t) if code else t for code, t in _java_segments(body))
    used = sorted({fqn for fqn in by_simple.values() if fqn.rsplit(".", 1)[0] != pkg})
    block = "".join(f"import {i};\n" for i in used)
    return java[:head_end] + ("\n" + block if block else "") + "\n" + body.lstrip("\n")


def _drop_marker(java: str) -> str:
    return re.sub(r"^.*" + re.escape(SEMANTICS_MARKER) + r".*\n", "", java, flags=re.M)


def _code_lines(java: str) -> list[str]:
    """Code of a Java file line by line, comments and imports removed, qualified names shortened, whitespace squeezed."""
    code = "".join(t if c else ("\n" * t.count("\n") if t.startswith("/") else t) for c, t in _java_segments(java))
    out = []
    for ln in code.splitlines():
        ln = re.sub(r"\s+", " ", _FQN_RX.sub(lambda m: m.group(2), ln)).strip()
        if ln and not re.match(r"(?:import|package)\s", ln) and ln not in ("{", "}", "};", ")", "});"):
            out.append(ln)
    return out


def _imports(java: str) -> list[str]:
    return sorted(set(re.findall(r"^\s*import\s+([\w.]+)\s*;", java, re.M)))


def _same_code(a: str, b: str) -> bool:
    """Same code, ignoring comments, formatting and import order - but not which classes are imported (javax/jakarta)."""
    norm = lambda j: [re.sub(r"\s+", " ", ln).strip() for ln in
                      "".join(t if c else ("\n" * t.count("\n") if t.startswith("/") else t) for c, t in _java_segments(j)).splitlines()
                      if ln.strip() and not re.match(r"\s*import\s", ln)]
    return _imports(a) == _imports(b) and norm(a) == norm(b)


def write_generated(f: Path, text: str, root: Path, what: str, features: list[tuple[str, str]] = (),
                    variants: tuple[str, ...] = ()) -> tuple[list[str], list[str]]:
    """Create or bring up to date a class this tool generates - also when its 'Generated by' line was removed or the
    file was written/edited by hand: what it lacks is reported, code the tool does not generate is listed (git history
    has it), then it is regenerated. A version that differs only in formatting/comments/import order is left alone."""
    changes, todo = [], []
    cur = read(f) if f.exists() else None
    if cur is not None and SEMANTICS_MARKER not in cur:
        text = _drop_marker(text)              # the line was removed on purpose: keep it out
    if cur is not None and (cur == text or _same_code(cur, text)):
        return changes, todo
    f.parent.mkdir(parents=True, exist_ok=True)
    write_file(f, text)
    if cur is None:
        return [f"{rel(f, root)}: {what} (generated)"], todo
    missing = [d for d, rx in features if re.search(rx, text) and not re.search(rx, cur)]
    known = set(_code_lines(text)).union(*(_code_lines(v) for v in variants))
    own = [ln for ln in _code_lines(cur) if ln not in known]
    changes.append(f"{rel(f, root)}: {what} (" + ("re-created; it lacked: " + "; ".join(missing) if missing else "updated") + ")")
    if own:
        todo.append(f"{rel(f, root)} was regenerated - it had {len(own)} line(s) the tool does not generate (an older tool "
                    f"version or your own code; the previous version is in git history), e.g.: " + " | ".join(own[:4]))
    return changes, todo


SEMANTICS_FEATURES = {
    "OpenJpaSemanticsIntegrator.java": [
        ("hibernate.check_nullability switched off", r"setCheckNullability\(\s*false"),
        ("insert/delete listener registered", r"EventType\.PRE_INSERT"),
        ("listeners re-checked after all integrators", r"SessionFactoryObserver"),
        ("merge listener installed", r"OpenJpaMergeEventListener"),
        ("persist listener installed", r"OpenJpaPersistEventListener"),
        ("load listener installed (objects already in the session win)", r"OpenJpaLoadEventListener"),
        ("UPDATE writes only changed columns (dynamic-update)", r"setDynamicUpdate\(\s*true"),
        ("references to missing rows read as null", r"setIgnoreNotFound\(\s*true"),
    ],
    "OpenJpaInsertStateListener.java": [
        ("values set after persist() go into the INSERT", r"onPreInsert"),
        ("persist + remove before flush writes nothing", r"onPreDelete"),
        ("NOT NULL references kept when deleting", r"keepReferencesOnDelete"),
    ],
    "OpenJpaMergeEventListener.java": [
        ("merge() of a managed entity only cascades", r"entityIsPersistent"),
        ("new objects swapped for their merged copy (no second INSERT)", r"useMergedCopies"),
        ("several copies of a row in one merge()", r"EntityCopyObserver"),
    ],
    "OpenJpaPersistEventListener.java": [
        ("persist cascade keeps detached entities as references", r"isDetached"),
    ],
    "OpenJpaDeleteReferencesListener.java": [
        ("NOT NULL references kept when deleting", r"getDeletedState"),
    ],
    "HibernateProxyAwareTraversableResolver.java": [
        ("Bean Validation skips Hibernate proxies", r"HibernateProxy"),
    ],
}
SEMANTICS_CLASSES = ("OpenJpaSemanticsIntegrator.java", "OpenJpaInsertStateListener.java", "OpenJpaMergeEventListener.java",
                     "OpenJpaPersistEventListener.java", "OpenJpaLoadEventListener.java", "OpenJpaDeleteReferencesListener.java")



def fix_proxy_validation(root: Path, mod: Path, pkg: str, src_dir: Path, hibernate5: bool) -> tuple[list[str], list[str]]:
    """Bean Validation on Hibernate proxies (only when Bean Validation is used in the project)."""
    changes, todo = [], []
    uses_bv = any(re.search(r"\b(?:javax|jakarta)\.validation\b", read(p) or "") for p in java_sources(root, main_only=True))
    if not uses_bv:
        return changes, todo
    ns = "javax" if hibernate5 else "jakarta"
    f = src_dir / "HibernateProxyAwareTraversableResolver.java"
    text = organize_imports(_SEM_RESOLVER.format(pkg=pkg, ns=ns, marker=SEMANTICS_MARKER))
    other = organize_imports(_SEM_RESOLVER.format(pkg=pkg, ns="jakarta" if hibernate5 else "javax", marker=SEMANTICS_MARKER))
    c_, t_ = write_generated(f, text, root, "Bean Validation skips Hibernate proxies",
                             SEMANTICS_FEATURES["HibernateProxyAwareTraversableResolver.java"], (other,))
    changes += c_
    todo += t_
    fq = f"{pkg}.HibernateProxyAwareTraversableResolver"
    vx = mod / "src/main/resources/META-INF/validation.xml"
    vt = read(vx) if vx.exists() else None
    original = vt or ""
    resolver_el = f"    <traversable-resolver>{fq}</traversable-resolver>\n"
    if vt is None:
        new = f'<?xml version="1.0" encoding="UTF-8"?>\n{_VALIDATION_XML[ns]}\n{resolver_el}</validation-config>\n'
    else:
        m = re.search(r"<traversable-resolver>\s*([\w.$]+)\s*</traversable-resolver>", vt)
        if m and m.group(1) != fq and m.group(1).endswith(".HibernateProxyAwareTraversableResolver"):
            vt = vt.replace(m.group(1), fq)            # ours, moved to another package
            m = re.search(r"<traversable-resolver>\s*([\w.$]+)\s*</traversable-resolver>", vt)
        if m and m.group(1) != fq:
            todo.append(f"BLOCKING: {rel(vx, root)} already sets traversable-resolver {m.group(1)} - it must skip Hibernate "
                        f"proxies (see {fq}), or @NotNull on proxied entities fails")
            return changes, todo
        new = vt if m else re.sub(r"(<validation-config\b[^>]*>[ \t]*\n?)", lambda x: x.group(1) + resolver_el, vt, count=1)
    if new != original:
        vx.parent.mkdir(parents=True, exist_ok=True)
        write_file(vx, new)
        changes.append(f"{rel(vx, root)}: traversable-resolver {fq} (Hibernate proxies: their fields are always null)")
    return changes, todo


def _semantics_sources(pkg: str, hibernate5: bool, missing_refs_null: bool = False, deferred: bool = True,
                       global_dynamic: bool = True, merge_listener: bool = True) -> dict:
    """The generated classes. deferred: early persist() emulation (insert state at flush, check_nullability off);
    global_dynamic: dynamic-update for every entity. Both off in --openjpa-compat code once the code no longer needs them."""
    if hibernate5:
        lv = dict(variant="5.6", flush_factory="event.getSession().getFactory()", insert_factory="event.getSession().getFactory()",
                  pc="getPersistenceContext", values="getPropertyValues")
        iv = dict(variant="5.6", boot_import="",
                  integrate_params="Metadata metadata, SessionFactoryImplementor sessionFactory, SessionFactoryServiceRegistry serviceRegistry",
                  registry="serviceRegistry.getService(EventListenerRegistry.class)")
    else:
        lv = dict(variant="6/7", flush_factory="event.getFactory()", insert_factory="event.getFactory()",
                  pc="getPersistenceContextInternal", values="getValues")
        iv = dict(variant="6/7", boot_import="import org.hibernate.boot.spi.BootstrapContext;\n",
                  integrate_params="Metadata metadata, BootstrapContext bootstrapContext, SessionFactoryImplementor sessionFactory",
                  registry="sessionFactory.getServiceRegistry().getService(EventListenerRegistry.class)")
    mv = dict(variant="5.6", ctx_type="java.util.Map", ctx_put="((org.hibernate.event.internal.MergeContext) copyCache)",
              ctx_class="org.hibernate.event.internal.MergeContext") if hibernate5 \
        else dict(variant="6/7", ctx_type="org.hibernate.event.spi.MergeContext", ctx_put="copyCache",
                  ctx_class="org.hibernate.event.spi.MergeContext")
    pv = dict(variant="5.6", ctx_type="java.util.Map", pc="getPersistenceContext") if hibernate5 \
        else dict(variant="6/7", ctx_type="org.hibernate.event.spi.PersistContext", pc="getPersistenceContextInternal")
    ldv = dict(variant="5.6", pc="getPersistenceContext",
               persister="source.getFactory().getMetamodel().entityPersister(event.getEntityClassName())") if hibernate5 \
        else dict(variant="6/7", pc="getPersistenceContextInternal",
                  persister="source.getFactory().getMappingMetamodel().getEntityDescriptor(event.getEntityClassName())")
    raw = _semantics_raw(pkg, mv, pv, lv, iv, hibernate5, missing_refs_null)
    raw["OpenJpaLoadEventListener.java"] = _SEM_LOAD.format(pkg=pkg, marker=SEMANTICS_MARKER, **ldv)
    integ = raw["OpenJpaSemanticsIntegrator.java"]
    if not global_dynamic:
        integ = _cut_part(integ, _INTEG_DYNAMIC, "")
        integ = _cut_part(integ, _INTEG_DOC_DYNAMIC, "")
    if not deferred:
        del raw["OpenJpaInsertStateListener.java"]
        raw["OpenJpaDeleteReferencesListener.java"] = _SEM_DELETE_REFS.format(pkg=pkg, marker=SEMANTICS_MARKER, variant=lv["variant"])
        integ = _cut_part(integ, _INTEG_NULLABILITY, "")
        integ = _cut_part(integ, _INTEG_DOC_NULLABILITY, "")
        integ = _cut_part(integ, _INTEG_ACTIVE_LOG, '        LOG.info("OpenJPA semantics active (org.hibernate.flushMode="\n'
                     '                + sessionFactory.getProperties().get("org.hibernate.flushMode") + "; hibernate.properties: " + properties + ")");\n')
        for t in ("PRE_INSERT", "PRE_DELETE"):
            integ = _cut_part(integ, f"        registry.prependListeners(EventType.{t}, listener);\n", "")
            integ = _cut_part(integ, f"                ensure(registry, EventType.{t}, listener);\n", "")
        integ = integ.replace("OpenJpaInsertStateListener", "OpenJpaDeleteReferencesListener")
    if not merge_listener:
        del raw["OpenJpaMergeEventListener.java"]
        integ = _cut_part(integ, "                replaceDefaultMerge(registry);\n", "")
        integ = re.sub(r"    /\*\* merge\(\) of managed entities like OpenJPA.*?\n    }\n\n", "", integ, count=1, flags=re.S)
        integ = _cut_part(integ, "import org.hibernate.event.internal.DefaultMergeEventListener;\n", "")
        integ = _cut_part(integ, "import org.hibernate.event.spi.MergeEventListener;\n", "")
    raw["OpenJpaSemanticsIntegrator.java"] = integ
    return {k: organize_imports(v) for k, v in raw.items()}


_INTEG_DYNAMIC = (
    "        int dynamicUpdate = 0;\n"
    "        for (org.hibernate.mapping.PersistentClass entity : metadata.getEntityBindings()) {\n"
    "            if (!entity.useDynamicUpdate()) {\n"
    "                entity.setDynamicUpdate(true);\n"
    "                dynamicUpdate++;\n"
    "            }\n"
    "        }\n"
    '        LOG.info("OpenJPA update semantics: UPDATE writes only changed columns (dynamic-update switched on for "\n'
    '                + dynamicUpdate + " entities)");\n')
_INTEG_DOC_DYNAMIC = (
    " * And makes every entity \"dynamic-update\" (like @DynamicUpdate): an UPDATE writes only the changed columns, as OpenJPA\n"
    " * did. Hibernate otherwise writes all columns and overwrites what another statement (JPQL/native bulk update, another\n"
    " * transaction) changed in the meantime with the entity's stale values.\n")
_INTEG_NULLABILITY = (
    "        boolean configured = sessionFactory.getSessionFactoryOptions().isCheckNullability();\n"
    "        sessionFactory.getSessionFactoryOptions().setCheckNullability(false);\n")
_INTEG_DOC_NULLABILITY = (
    " * Also switches off Hibernate's own not-null check in persist() (hibernate.check_nullability): OpenJPA let the\n"
    " * database check NOT NULL at INSERT time. Done here so that no other configuration source can turn it back on.\n")
_INTEG_ACTIVE_LOG = (
    '        LOG.info("OpenJPA persist semantics active (values set after persist() go into the INSERT; "\n'
    '                + "hibernate.check_nullability was " + configured + ", now false; org.hibernate.flushMode="\n'
    '                + sessionFactory.getProperties().get("org.hibernate.flushMode") + "; hibernate.properties: " + properties + ")");\n')


def _cut_part(text: str, part: str, by: str) -> str:
    if part not in text:
        raise AssertionError("template part not found: " + part[:60])
    return text.replace(part, by, 1)


def _semantics_raw(pkg, mv, pv, lv, iv, hibernate5, missing_refs_null) -> dict:
    return {"OpenJpaMergeEventListener.java": _SEM_MERGE.format(pkg=pkg, marker=SEMANTICS_MARKER, **mv),
            "OpenJpaPersistEventListener.java": _SEM_PERSIST.format(pkg=pkg, marker=SEMANTICS_MARKER, **pv),
            "OpenJpaInsertStateListener.java": _SEM_LISTENER.format(pkg=pkg, marker=SEMANTICS_MARKER, **lv),
            "OpenJpaSemanticsIntegrator.java": _SEM_INTEGRATOR.format(
                pkg=pkg, marker=SEMANTICS_MARKER, service=SEMANTICS_SERVICE,
                not_found_call=_NOT_FOUND_CALL.format(loop=_unbrace(_NOT_FOUND_LOOP[hibernate5])) if missing_refs_null else "",
                not_found_method=_unbrace(_NOT_FOUND_METHOD[hibernate5]) if missing_refs_null else "", **iv)}


def _unbrace(java: str) -> str:
    """Template text inserted as a format() value: its doubled braces are not collapsed by format()."""
    return java.replace("{{", "{").replace("}}", "}")


def migrated_from_openjpa(root: Path) -> bool:
    """The branch went through the OpenJPA -> Hibernate conversion (this tool's commit, its id generator, or the files)."""
    if any(p.name in SEMANTICS_CLASSES for p in java_sources(root, main_only=True)):
        return True                     # the generated classes, also when their 'Generated by' line was removed
    if any(p.name == "org.hibernate.integrator.spi.Integrator" and ".OpenJpaSemanticsIntegrator" in (read(p) or "")
           for p in walk(root)):
        return True
    if "OpenJPA -> Hibernate" in git(root, "log", "--format=%s", check=False):
        return True
    return any("OPENJPA_SEQUENCE_TABLE" in (read(p) or "") for p in java_sources(root, main_only=True))


def _persistence_module(root: Path) -> tuple[Path, str] | None:
    """(module dir, package for the generated classes): the module with most @Entity classes, below their common package."""
    per_mod: dict[Path, list[str]] = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if re.search(r"^\s*@(?:[\w.]+\.)?Entity\b", t, re.M):
            pm = re.search(r"^\s*package\s+([\w.]+)\s*;", t, re.M)
            if pm:
                per_mod.setdefault(module_of(p, root), []).append(pm.group(1))
    if not per_mod:
        return None
    mod, pkgs = max(per_mod.items(), key=lambda kv: len(kv[1]))
    parts = [x.split(".") for x in pkgs]
    common = []
    for seg in zip(*parts):
        if len(set(seg)) != 1:
            break
        common.append(seg[0])
    base = ".".join(common) if len(common) >= 2 else pkgs[0]
    return mod, base + ".hibernate"


def fix_openjpa_semantics(root: Path, boot_line: str, missing_refs: str | None = None,
                          compat: str | None = None) -> tuple[list[str], list[str]]:
    """Generate (or refresh to the Hibernate version of this Boot line) the listeners that give persist() OpenJPA semantics.

    missing_refs: "null" = a reference to a missing row reads as null (OpenJPA), "exception" = Hibernate's default,
    None = keep what the generated integrator already does.
    compat: "code" (default) = the code is rewritten the Hibernate way and only what it still needs is generated (early
    persist emulation only while early persists remain; @DynamicUpdate on bulk-updated entities instead of on all);
    "listeners" = emulate OpenJPA for unchanged code (early persists, dynamic-update everywhere)."""
    changes, todo = [], []
    existing = [p for p in java_sources(root, main_only=True) if p.name == "OpenJpaSemanticsIntegrator.java"]
    if existing:
        src_dir = existing[0].parent
        mod = module_of(existing[0], root)
        pm = re.search(r"^\s*package\s+([\w.]+)\s*;", read(existing[0]) or "", re.M)
        pkg = pm.group(1) if pm else None
    else:
        found = _persistence_module(root)
        if not found:
            return changes, todo
        mod, pkg = found
        src_dir = mod / "src/main/java" / Path(*pkg.split("."))
    if not pkg:
        return changes, todo
    hibernate5 = boot_line.startswith("2")
    integ = src_dir / "OpenJpaSemanticsIntegrator.java"
    current = read(integ) if integ.exists() else ""
    refs_null = (MISSING_REFS_MARK in (current or "") or bool(re.search(r"setIgnoreNotFound\(\s*true", current or ""))) \
        if missing_refs is None else missing_refs == "null"
    compat = compat or read_state(root).get("openjpa_compat") or "code"
    if compat == "listeners":
        deferred, global_dynamic, early, merges = True, True, [], []
    else:
        early = fix_early_persists(root, apply=False)[1]
        merges = fix_redundant_merges(root, apply=False)[1]
        deferred, global_dynamic = bool(early), False
    merge_listener = compat == "listeners" or bool(merges)
    variants = [_semantics_sources(pkg, h5, rn, d, g, ml) for h5 in (True, False) for rn in (True, False)
                for d in (True, False) for g in (True, False) for ml in (True, False)]
    generated = _semantics_sources(pkg, hibernate5, refs_null, deferred, global_dynamic, merge_listener)
    for name, text in generated.items():
        c_, t_ = write_generated(src_dir / name, text, root, f"OpenJPA semantics for Hibernate {'5.6' if hibernate5 else '6/7'}",
                                 SEMANTICS_FEATURES.get(name, []), tuple(v[name] for v in variants if name in v))
        changes += c_
        todo += t_
    for name in SEMANTICS_CLASSES:                       # generated earlier, not needed any more
        f = src_dir / name
        if name not in generated and f.exists():
            f.unlink()
            changes.append(f"{rel(f, root)}: removed - not needed any more ({'no early persist left in the code' if 'Insert' in name else 'replaced'})")
    if compat != "listeners":
        if early:
            todo.append(f"{len(early)} early persist(s) could not be rewritten automatically (listed above) - until they are fixed, "
                        f"OpenJpaInsertStateListener and hibernate.check_nullability=false stay generated and emulate OpenJPA for them")
        if merges:
            todo.append(f"{len(merges)} save()/merge() call(s) that may hit an already loaded entity (listed above) - until they are "
                        f"resolved, OpenJpaMergeEventListener stays generated (merge() of a loaded entity only cascades, as in OpenJPA)")
        bc_, bt_ = fix_bulk_update_entities(root)
        changes += bc_
        todo += bt_
        if changes:
            todo.append("OpenJPA compatibility that is still generated, because no code change can replace it safely: "
                        "OpenJpaDeleteReferencesListener (delete without nulling NOT NULL references, no foreign keys in the "
                        "database), " + ("OpenJpaMergeEventListener (merge() of managed entities only cascades), " if merge_listener else "")
                        + "OpenJpaPersistEventListener "
                        "(persist cascade onto detached entities), OpenJpaLoadEventListener (objects already in the session win)"
                        + (", not-found=ignore on references (--openjpa-missing-references null)" if refs_null else ""))
    pc_, pt_ = fix_proxy_validation(root, mod, pkg, src_dir, hibernate5)
    changes += pc_
    todo += pt_
    res = mod / "src/main/resources"
    svc = res / SEMANTICS_SERVICE
    line = f"{pkg}.OpenJpaSemanticsIntegrator"
    lines = [l.strip() for l in (read(svc) or "").splitlines() if l.strip()] if svc.exists() else []
    stale = [l for l in lines if l.endswith(".OpenJpaSemanticsIntegrator") and l != line]
    if stale:                      # generated classes moved to another package: drop the old registration
        lines = [l for l in lines if l not in stale]
        svc.parent.mkdir(parents=True, exist_ok=True)
        write_file(svc, "\n".join(lines + ([line] if line not in lines else [])) + "\n")
        changes.append(f"{rel(svc, root)}: registration moved to {line}")
        lines = lines + ([line] if line not in lines else [])
    if line not in lines:
        svc.parent.mkdir(parents=True, exist_ok=True)
        write_file(svc, "\n".join(lines + [line]) + "\n")
        changes.append(f"{rel(svc, root)}: registers {line}")
    hp = res / "hibernate.properties"
    hpt = read(hp) or "" if hp.exists() else ""
    ours = re.compile(r"(?m)^# spring-migrate: OpenJPA semantics - required values may be set after persist\(\);.*\n"
                      r"(?:#.*\n)*hibernate\.check_nullability=false\n?")
    if not deferred:
        if ours.search(hpt):
            new = ours.sub("", hpt).strip("\n")
            if new:
                write_file(hp, new + "\n")
            else:
                hp.unlink()
            changes.append(f"{rel(hp, root)}: hibernate.check_nullability=false removed - entities are filled before persist() now")
    elif not re.search(r"(?m)^\s*hibernate\.check_nullability\s*[=:]", hpt):
        add = ("# spring-migrate: OpenJPA semantics - required values may be set after persist(); the database checks NOT NULL\n"
               "# at INSERT time (Hibernate would reject the entity in persist() already). Read by Hibernate for every\n"
               "# persistence unit, however it is configured (Spring Boot, persistence.xml, own EntityManagerFactory).\n"
               "hibernate.check_nullability=false\n")
        hp.parent.mkdir(parents=True, exist_ok=True)
        write_file(hp, (hpt.rstrip("\n") + "\n\n" if hpt.strip() else "") + add)
        changes.append(f"{rel(hp, root)}: hibernate.check_nullability=false (NOT NULL checked by the database at INSERT, like OpenJPA)")
    hpt = read(hp) or "" if hp.exists() else ""
    copies = re.compile(r"(?m)^# spring-migrate: several copies of the same row in one merge\(\).*\n(?:#.*\n)*"
                        r"hibernate\.event\.merge\.entity_copy_observer=allow\n?")
    if not merge_listener and not re.search(r"(?m)^\s*hibernate\.event\.merge\.entity_copy_observer\s*[=:]", hpt):
        add = ("# spring-migrate: several copies of the same row in one merge() (a detached graph that reaches a row twice) are\n"
               "# merged, as OpenJPA did - Hibernate's documented setting for it (default: exception)\n"
               "hibernate.event.merge.entity_copy_observer=allow\n")
        hp.parent.mkdir(parents=True, exist_ok=True)
        write_file(hp, (hpt.rstrip("\n") + "\n\n" if hpt.strip() else "") + add)
        changes.append(f"{rel(hp, root)}: hibernate.event.merge.entity_copy_observer=allow (several copies of a row in one merge())")
    elif merge_listener and copies.search(hpt):
        new = copies.sub("", hpt).strip("\n")
        if new:
            write_file(hp, new + "\n")
        else:
            hp.unlink()
    # an explicit setting elsewhere overrides hibernate.properties
    for f in (config_files(root, include_test=False) + [x for x in walk(root) if x.name == "persistence.xml" and "/src/main/" in x.as_posix()]
              if deferred else []):
        t = read(f) or ""
        if re.search(r"hibernate\.check_nullability[\"']?\s*(?:[=:]|value\s*=\s*\")\s*\"?true", t):
            todo.append(f"{rel(f, root)} sets hibernate.check_nullability=true - OpenJpaSemanticsIntegrator switches it off at startup "
                        f"(OpenJPA semantics); remove the setting to avoid confusion")
    ident = sorted({rel(p, root) for p in java_sources(root, main_only=True)
                    if re.search(r"GenerationType\.IDENTITY", read(p) or "")})
    if ident and deferred:
        todo.append(f"{len(ident)} entit(ies) use GenerationType.IDENTITY ({', '.join(ident[:5])}): the database creates the id in the "
                    f"INSERT, so Hibernate inserts in persist() and the generated listener cannot defer it - for these entities "
                    f"the early persists listed above must be fixed in the code")
    return changes, todo


def parse_openjpa_settings(text: str) -> dict:
    """openjpa.* settings in any of the usual forms: key=value (properties, also inside pipe-separated maps such as
    jpaPropertyMap.base={openjpa.A=x|openjpa.B=y}), persistence.xml <property name= value=>, Java map puts."""
    t = re.sub(r"\\\r?\n[ \t]*", "", text)                       # properties line continuations
    out = {}
    for m in re.finditer(r'name\s*=\s*"(openjpa\.[\w.]+)"\s+value\s*=\s*"([^"]*)"', t):
        out.setdefault(m.group(1), m.group(2).strip())
    for m in re.finditer(r'"(openjpa\.[\w.]+)"\s*,\s*"((?:[^"\\]|\\.)*)"', t):
        out.setdefault(m.group(1), m.group(2).strip())
    for m in re.finditer(r'(?<!\$\{)(?<![\w.$"])(openjpa\.[\w.]+)\s*[=:]\s*', t):
        if m.group(1) in out:
            continue
        i, depth, val = m.end(), 0, []
        while i < len(t):
            c = t[i]
            if t.startswith("${", i):
                depth += 1
                val.append("${")
                i += 2
                continue
            if c in "(":
                depth += 1
            elif c in ")}" and depth > 0:
                depth -= 1
            elif depth == 0 and c in "|}\n\"<;":
                break
            val.append(c)
            i += 1
        out[m.group(1)] = "".join(val).strip()
    return out


_BASE_OPENJPA_FILES: dict = {}


def _openjpa_files_at(root: Path, base: str) -> dict:
    """Configuration and Java files (not tests) that mention openjpa.* at commit base - read once per commit, with one
    `git grep` (one `git show` per file of a large project took minutes, more on Windows)."""
    key = (str(root), base)
    if key not in _BASE_OPENJPA_FILES:
        files = {}
        hits = git(root, "-c", "core.quotepath=off", "grep", "-l", "-F", "-e", "openjpa.", base, "--",
                   "*.properties", "*.yml", "*.yaml", "*.xml", "*.java", check=False)
        for line in hits.splitlines():
            n = line[len(base) + 1:] if line.startswith(base + ":") else line
            if n and "/test/" not in n:
                files[n] = git(root, "show", f"{base}:{n}", check=False)
        _BASE_OPENJPA_FILES[key] = files
    return dict(_BASE_OPENJPA_FILES[key])


def original_openjpa_settings(root: Path) -> dict:
    """The OpenJPA settings the project had before the migration (its pre-migration commit), plus any still present."""
    base = migration_base(root)
    files = _openjpa_files_at(root, base) if base else {}
    for p in walk(root):
        if p.suffix in (".properties", ".yml", ".yaml", ".xml", ".java") and "/src/test/" not in p.as_posix():
            txt = read(p) or ""
            if "openjpa." in txt and rel(p, root) not in files:
                files[rel(p, root)] = txt
    out = {}
    for txt in files.values():
        for k, v in parse_openjpa_settings(txt).items():
            out.setdefault(k, v)
    return out


# Hibernate 5 setting names that Hibernate 6/7 silently ignore (verified: no reference in hibernate-core 6.6 / 7.4;
# an interceptor configured under hibernate.ejb.interceptor is never called there)
LEGACY_HIBERNATE_KEYS = {"hibernate.ejb.interceptor.session_scoped": "hibernate.session_factory.session_scoped_interceptor",
                         "hibernate.ejb.interceptor": "hibernate.session_factory.interceptor"}


_DDL_NOTE = "not a Hibernate setting, it never had an effect (the key is hibernate.hbm2ddl.auto)"


def _fix_dead_ddl_auto(f: Path, root: Path) -> tuple[list[str], list[str]]:
    """hibernate.ddl-auto (also as spring.jpa.properties.hibernate.ddl-auto or inside a pipe-separated map) is ignored by
    Hibernate. =none says what happens anyway and becomes hibernate.hbm2ddl.auto=none; any other value never took effect,
    so it is removed (with a comment) rather than switched on - turning on update/create now would change the schema."""
    changes = []
    t = read(f) or ""
    if f.suffix == ".properties":
        def decide(pk, k, v):
            if k != "hibernate.ddl-auto":
                return None
            if v.lower() == "none":
                return [("hibernate.hbm2ddl.auto", v)], None
            return [], f"# spring-migrate: removed hibernate.ddl-auto={v} from {pk} - {_DDL_NOTE}"
        new, events = _edit_pipe_maps(t, decide)
        if write_if_changed(f, t, new):
            changes.append(f"{rel(f, root)}: hibernate.ddl-auto inside {', '.join(dict.fromkeys(e[0] for e in events))} "
                           f"-> hibernate.hbm2ddl.auto=none / removed ({_DDL_NOTE})")
    cf = ConfigFile(f)
    for e in cf.entries():
        if re.fullmatch(r"(?:spring\.jpa\.properties\.)?hibernate\.ddl-auto", e["key"]) and not (
                e["key"] == "hibernate.ddl-auto" and _placeholder_users(root, e["key"])):     # a ${...} value source stays
            val = str(e.get("value") or "")
            if val.lower() == "none":
                target = e["key"].replace("hibernate.ddl-auto", "hibernate.hbm2ddl.auto")
                cf.remove(e["key"])
                if cf.get(target) is None:
                    cf.put(target, val, doc=e.get("doc", 0))
            else:
                cf.comment_out(e["key"], f"{e['key']}={val} is {_DDL_NOTE}")
            if cf.save():
                changes.append(f"{rel(f, root)}: {e['key']}={val} -> " + ("hibernate.hbm2ddl.auto=none" if val.lower() == "none"
                                                                          else f"commented out ({_DDL_NOTE})"))
            cf = ConfigFile(f)
    return changes, []


def fix_hibernate_legacy_settings(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    for f in walk(root):
        if f.suffix not in (".properties", ".yml", ".yaml", ".xml", ".java"):
            continue
        t = read(f) or ""
        if "hibernate." not in t:
            continue
        new = t
        for old, repl in LEGACY_HIBERNATE_KEYS.items():
            new = re.sub(re.escape(old) + r"(?![\w.])", repl, new)
        if write_if_changed(f, t, new):
            changes.append(f"{rel(f, root)}: Hibernate 5 setting names -> Hibernate 6 (hibernate.ejb.interceptor is ignored by "
                           f"Hibernate 6/7 - the interceptor never ran)")
        if f.suffix in (".properties", ".yml", ".yaml") and "ddl-auto" in new:
            c, t2 = _fix_dead_ddl_auto(f, root)
            changes += c
            new = read(f) or ""
        if f.suffix == ".properties":
            # pipe-separated maps continued over lines: an entry line ending in \ without | swallows the next entry
            lines = new.split("\n")
            piped = sum(1 for l in lines if l.rstrip().endswith("|\\"))
            if piped >= 2:
                for i, l in enumerate(lines[:-1]):
                    s = l.rstrip()
                    if s.endswith("\\") and not s.endswith("|\\") and not s.endswith("=\\") and "=" in s \
                            and re.match(r"\s*[\w.\-]+\s*=", lines[i + 1]) and not s.lstrip().startswith("#"):
                        todo.append(f"BLOCKING: {rel(f, root)}:{i + 1}: `{s.strip()}` misses the `|` before the line break - the next "
                                    f"entry is glued onto its value ({lines[i + 1].strip()[:60]})")
    return changes, todo


# Hibernate 6/7 map some attribute types differently from Hibernate 5 (and OpenJPA), so the existing schema and its rows
# no longer match. Hibernate's own settings restore the old mapping (verified on Hibernate 6.6 and 7.4 against 5.6: same raw
# values, ddl-auto=validate passes against the Hibernate 5 column types, HQL `= true` matches the SMALLINT 1).
# Ordinal enums need nothing: TINYINT vs an INTEGER column passes validation, the values are the same.
#   key, value, attribute types it is for, why (comment in hibernate.properties)
_HIBERNATE5_STORAGE = (
    ("hibernate.type.preferred_boolean_jdbc_type", "SMALLINT", ("boolean", "Boolean"),
     "booleans stay SMALLINT 1/0 on DB2, as Hibernate 5 and OpenJPA created and wrote them - Hibernate 6+ maps them to\n"
     "# BOOLEAN on DB2 11+ (schema validation fails, queries compare the SMALLINT columns with true/false)"),
    ("hibernate.type.preferred_instant_jdbc_type", "TIMESTAMP", ("Instant",),
     "Instant is written as a TIMESTAMP in the JVM time zone (hibernate.jdbc.time_zone if set), as Hibernate 5 did -\n"
     "# Hibernate 6+ binds it in UTC, which shifts new rows against the existing ones by the zone offset on databases\n"
     "# without time zone types (e.g. DB2)"),
    ("hibernate.timezone.default_storage", "NORMALIZE", ("OffsetDateTime", "ZonedDateTime", "OffsetTime"),
     "OffsetDateTime/ZonedDateTime are normalized to the JVM time zone (hibernate.jdbc.time_zone if set), as Hibernate 5\n"
     "# did - Hibernate 6.2+ normalizes them to UTC on databases without time zone types (e.g. DB2), shifting new rows\n"
     "# against the existing ones, and expects TIMESTAMP WITH TIME ZONE columns elsewhere"),
    ("hibernate.type.preferred_duration_jdbc_type", "BIGINT", ("Duration",),
     "Duration stays a BIGINT of nanoseconds, as Hibernate 5 created it - Hibernate 6+ expects NUMERIC(21)\n"
     "# (same values, but schema validation fails)"),
    ("hibernate.type.wrapper_array_handling", "LEGACY", ("Byte[]", "Character[]"),
     "Byte[]/Character[] attributes are stored like byte[]/char[] (VARBINARY/VARCHAR), as in Hibernate 5 - Hibernate\n"
     "# 6.2+ refuses to start with them; not needed any more once they are byte[]/char[]"),
)
_DB2_HINT_RX = re.compile(r"jdbc:db2:|\bDB2\w*Dialect\b|\bcom\.ibm\.db2\b|\bdb2jcc\w*|<artifactId>\s*jcc\s*</artifactId>|"
                          r"\bDB2Dictionary\b|\bMODE=DB2\b|\bDb2Container\b|\bspring\.jpa\.database\s*[=:]\s*[\"']?db2\b", re.I)
# a field of an entity class: annotations, modifiers, type, name (static/transient fields do not match)
_ENTITY_FIELD_RX = re.compile(r"(?m)^[ \t]*((?:@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s+)*)(?:(?:private|protected|public|final)\s+)*"
                              r"([\w.]+(?:\s*<[^;=(){}]*>)?(?:\s*\[\s*\])*)\s+\w+\s*(?:=[^;]*)?;")


def _entity_attribute_types(root: Path) -> set[str]:
    """Simple type names of the persistent fields of @Entity/@MappedSuperclass/@Embeddable classes."""
    out = set()
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass|Embeddable)\b", t):
            continue
        mask = java_code_mask(t)
        for m in _ENTITY_FIELD_RX.finditer(mask):
            if mask.count("{", 0, m.start()) - mask.count("}", 0, m.start()) == 1 and "Transient" not in m.group(1):
                out.add(re.sub(r"<.*>|\s+", "", m.group(2)).rsplit(".", 1)[-1])
    return out


def _uses_db2(root: Path) -> bool:
    for p in walk(root):
        if p.suffix in (".properties", ".yml", ".yaml", ".xml", ".gradle", ".kts", ".java", ".env", ".conf", ".toml") \
                and _DB2_HINT_RX.search(read(p) or ""):
            return True
    dd = original_openjpa_settings(root).get("openjpa.jdbc.DBDictionary", "")
    return bool(re.match(r"\s*db2\b", dd, re.I) or "DB2Dictionary" in dd)


def _boolean_ddl(root: Path) -> tuple[list[str], list[str]]:
    """(main, test) DDL files that declare BOOLEAN columns: SQL scripts and Liquibase changelogs."""
    main, test = [], []
    for p in walk(root):
        if p.suffix == ".sql":
            t = re.sub(r"--[^\n]*|/\*.*?\*/", "", read(p) or "", flags=re.S)
            hit = re.search(r"\bBOOLEAN\b", t, re.I)
        elif p.suffix in (".xml", ".yaml", ".yml", ".json"):
            t = read(p) or ""
            hit = "databaseChangeLog" in t and re.search(r"""\btype["']?\s*[=:]\s*["']?boolean\b""", t, re.I)
        else:
            continue
        if hit:
            (test if "/src/test/" in p.as_posix() else main).append(rel(p, root))
    return main, test


def _ddl_columns(root: Path) -> dict[str, dict[str, str]]:
    """TABLE -> {COLUMN: type} from the project's own scripts (CREATE TABLE / ALTER TABLE ... ADD, Liquibase XML), main only."""
    tables: dict[str, dict[str, str]] = {}

    def name(x):
        return x.strip().strip('"`').rsplit(".", 1)[-1].strip('"`').upper()

    for p in walk(root):
        if "/src/test/" in p.as_posix() or p.suffix not in (".sql", ".xml", ".ddl"):
            continue
        t = read(p) or ""
        if p.suffix == ".xml":
            if "databaseChangeLog" not in t:
                continue
            for m in re.finditer(r"<(createTable|addColumn)\b([^>]*)>(.*?)</\1>", t, re.S):
                tn = re.search(r"\btableName\s*=\s*[\"']([^\"']+)", m.group(2))
                for cm in re.finditer(r"<column\b([^>]*)>", m.group(3)) if tn else ():
                    cn, ty = re.search(r"\bname\s*=\s*[\"']([^\"']+)", cm.group(1)), re.search(r"\btype\s*=\s*[\"']([^\"']+)", cm.group(1))
                    if cn and ty:
                        tables.setdefault(name(tn.group(1)), {})[name(cn.group(1))] = ty.group(1).upper()
            continue
        t = re.sub(r"--[^\n]*|/\*.*?\*/", "", t, flags=re.S)
        for m in re.finditer(r"(?i)\bcreate\s+(?:\w+\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w.\"`$]+)\s*\(", t):
            e = balanced(t, m.end() - 1)
            for part in split_top_level(t[m.end():e]) if e != -1 else ():
                cm = re.match(r"([\w\"`$]+)\s+(\w+)", part)
                if cm and cm.group(1).upper() not in ("CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "KEY", "PERIOD"):
                    tables.setdefault(name(m.group(1)), {})[name(cm.group(1))] = cm.group(2).upper()
        for m in re.finditer(r"(?i)\balter\s+table\s+([\w.\"`$]+)\s+([^;]*)", t):
            for cm in re.finditer(r"(?i)\b(?:add(?:\s+column)?)\s+(?!constraint\b|primary\b|foreign\b|unique\b|check\b)([\w\"`$]+)\s+(\w+)", m.group(2)):
                tables.setdefault(name(m.group(1)), {})[name(cm.group(1))] = cm.group(2).upper()
            for cm in re.finditer(r"(?i)\balter\s+(?:column\s+)?([\w\"`$]+)\s+set\s+data\s+type\s+(\w+)", m.group(2)):
                tables.setdefault(name(m.group(1)), {})[name(cm.group(1))] = cm.group(2).upper()
    return tables


def _boolean_columns(root: Path) -> tuple[dict[Path, list[str]], dict[Path, list[str]], list[str]]:
    """The entities' boolean fields by their column's type in the DDL scripts: (BOOLEAN, another type, not found)."""
    tables = _ddl_columns(root)
    booleans, others, unknown = {}, {}, []
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass|Embeddable)\b", t):
            continue
        mask = java_code_mask(t)
        for m in _ENTITY_FIELD_RX.finditer(mask):
            if m.group(2).rsplit(".", 1)[-1] not in ("boolean", "Boolean") or "Transient" in m.group(1) or "@Convert" in m.group(1) \
                    or "JdbcTypeCode" in m.group(1):
                continue
            fname = re.match(r"\s+(\w+)", mask[m.end(2):m.end()]).group(1)
            cls = _enclosing_class(t, m.start())
            col = next(annotation_spans(t[m.start():m.end()], "Column"), None)
            cname = (unquote_java(ann_attr(col[2], "name")) if col else None) or fname
            cands = {cname.strip('\\"').upper(), re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", cname).upper()}
            own = tables.get(_table_name(t, cls).upper()) if cls else None
            types = {ty for tab in ([own] if own is not None else tables.values()) for c, ty in tab.items() if c in cands}
            if not types or ("BOOLEAN" in types and len(types) > 1):
                unknown.append(f"{cls}.{fname}")
            else:
                (booleans if types == {"BOOLEAN"} else others).setdefault(p, []).append(fname)
    return booleans, others, unknown


def _annotate_fields(t: str, names: list[str], annotation: str) -> tuple[str, int]:
    """Put an annotation above these fields of an entity."""
    n = 0
    mask = java_code_mask(t)
    for m in reversed(list(_ENTITY_FIELD_RX.finditer(mask))):
        if re.match(r"\s+(\w+)", mask[m.end(2):m.end()]).group(1) in names:
            ls = m.start()
            ind = re.match(r"[ \t]*", t[ls:]).group(0)
            t = t[:ls] + f"{ind}{annotation}\n" + t[ls:]
            n += 1
    return t, n


def _hibernate_properties_file(root: Path) -> Path:
    """src/main/resources/hibernate.properties of the persistence module (where the generated OpenJPA classes live), or
    the project's only existing one - two of them on one classpath would hide each other."""
    existing = [p for p in java_sources(root, main_only=True) if p.name == "OpenJpaSemanticsIntegrator.java"]
    found = _persistence_module(root)
    mod = module_of(existing[0], root) if existing else (found[0] if found else root)
    hp = mod / "src/main/resources/hibernate.properties"
    if not hp.exists():
        others = [p for p in walk(root) if p.name == "hibernate.properties" and p.parent.as_posix().endswith("/src/main/resources")]
        if len(others) == 1:
            return others[0]
    return hp


def fix_hibernate5_storage(root: Path) -> tuple[list[str], list[str]]:
    """Keep how Hibernate 5 / OpenJPA stored booleans (DB2) and Instant/OffsetDateTime/ZonedDateTime: the rows already in
    the database were written that way. Only when the migration started on JPA 2 (javax.persistence - a project that ran
    on Hibernate 6 before has its data in the Hibernate 6 format already), only for attribute types the entities use, and
    never over a setting the project makes itself or removed after spring-migrate added it."""
    changes, todo = [], []
    if not _persistence_module(root) or not _base_matches(root, r"javax\.persistence|org\.apache\.openjpa"):
        return changes, todo
    types = _entity_attribute_types(root)
    state = read_state(root)
    done = set(state.get("hibernate5_storage") or [])
    texts = [read(p) or "" for p in walk(root) if p.suffix in (".properties", ".yml", ".yaml", ".xml", ".java", ".kt", ".groovy")
             and "/src/test/" not in p.as_posix()]
    hp = _hibernate_properties_file(root)
    hpt = read(hp) or "" if hp.exists() else ""
    add, written = [], []
    for key, value, for_types, why in _HIBERNATE5_STORAGE:
        used = sorted(set(for_types) & types)
        leaf = key.split(".", 2)[-1] if key.startswith("hibernate.type.") else "default_storage"
        if not used or key in done or any(re.search(r"(?<![a-z])" + leaf.replace("_", "[._]") + r"(?![a-z])", t, re.I) for t in texts):
            continue
        if key.endswith("boolean_jdbc_type"):
            if not _uses_db2(root):
                continue                           # BOOLEAN columns on other databases are the same in Hibernate 5 and 6/7
            ddl_main, ddl_test = _boolean_ddl(root)
            if ddl_main:
                as_boolean, as_number, unknown = _boolean_columns(root)
                if unknown:
                    todo.append(f"{', '.join(ddl_main[:3])} declare(s) BOOLEAN columns: Hibernate 6/7 map boolean attributes to BOOLEAN "
                                f"on DB2 11+, while tables created by Hibernate 5/OpenJPA use SMALLINT 1/0. The scripts do not show the "
                                f"column of {', '.join(unknown[:5])}{', ...' if len(unknown) > 5 else ''} - set {key}=SMALLINT in "
                                f"{rel(hp, root)} if these are SMALLINT, and @JdbcTypeCode(SqlTypes.BOOLEAN) on the BOOLEAN ones")
                    continue
                if as_boolean and not as_number:
                    continue                       # every boolean column is BOOLEAN: Hibernate 6/7's default
                for f, names in as_boolean.items():
                    ft = read(f) or ""
                    fnew, n = _annotate_fields(ft, names, "@JdbcTypeCode(SqlTypes.BOOLEAN)")
                    if n:
                        fnew = add_import(add_import(fnew, "org.hibernate.annotations.JdbcTypeCode"), "org.hibernate.type.SqlTypes")
                        write_file(f, fnew)
                        changes.append(f"{rel(f, root)}: @JdbcTypeCode(SqlTypes.BOOLEAN) on {', '.join(names)} - BOOLEAN columns in the "
                                       f"DDL scripts, the other boolean attributes are SMALLINT")
            if ddl_test:
                todo.append(f"{', '.join(ddl_test[:3])} declare(s) BOOLEAN columns for the tests: booleans are SMALLINT now (like the "
                            f"DB2 tables, {key}=SMALLINT) - use SMALLINT there if the tests validate the schema")
        add.append(f"# spring-migrate: {why}\n{key}={value}\n")
        written.append(key)
        changes.append(f"{rel(hp, root)}: {key}={value} (keeps the Hibernate 5 storage of {'/'.join(used)} attributes for the "
                       f"existing rows)")
    if not add:
        return changes, todo
    hp.parent.mkdir(parents=True, exist_ok=True)
    write_file(hp, (hpt.rstrip("\n") + "\n\n" if hpt.strip() else "") + "".join(add))
    for tp in (p for p in walk(root) if p.name == "hibernate.properties" and p.parent.as_posix().endswith("/src/test/resources")):
        tt = read(tp) or ""                         # hides the main one in the tests: same settings there
        extra = [a for a, k in zip(add, written) if not re.search(rf"(?m)^\s*{re.escape(k)}\s*[=:]", tt)]
        if extra:
            write_file(tp, (tt.rstrip("\n") + "\n\n" if tt.strip() else "") + "".join(extra))
            changes.append(f"{rel(tp, root)}: same settings for the tests (it hides {rel(hp, root)} on the test classpath)")
    if not (state.get("boot_line") or "2").startswith("2"):
        todo.append(f"this branch ran on Hibernate 6/7 before {rel(hp, root)} got {', '.join(written)}: rows it wrote into test "
                    f"databases in the meantime are stored the Hibernate 6 way - recreate or fix them")
    write_state(root, hibernate5_storage=sorted(done | set(written)))
    return changes, todo


_LOMBOK_EQUALS_RX = re.compile(r"^\s*@(?:lombok\.)?(?:Data|EqualsAndHashCode|Value)\b", re.M)
_GETTER_NONE_RX = re.compile(r"@(?:lombok\.)?Getter\s*\(\s*(?:value\s*=\s*)?(?:lombok\.)?(?:AccessLevel\.)?NONE\s*\)")


def fix_lombok_entity_equals(root: Path) -> tuple[list[str], list[str]]:
    """Lombok's equals/hashCode reads a field directly when it has no getter. On a Hibernate proxy that field is always
    null, so an entity is not even equal to itself (verified: OpenJPA true, Hibernate false). A PROTECTED getter is
    intercepted by the proxy and returns the real value - same results as OpenJPA, no public API change."""
    changes, todo = [], []
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass)\b", t) or not _LOMBOK_EQUALS_RX.search(t):
            continue
        if re.search(r"\bpublic\s+boolean\s+equals\s*\(\s*(?:final\s+)?Object\b", re.sub(r"(?s)static\s+class\s+\w+.*", "", t)):
            continue                                   # hand-written equals on the entity itself
        t0 = t
        what = []
        # doNotUseGetters = true: equals reads the fields directly - always null on a proxy. Without it Lombok uses the getters.
        dm = re.search(r"@(?:lombok\.)?EqualsAndHashCode\s*\(([^)]*)\)", t)
        if dm and re.search(r"doNotUseGetters\s*=\s*true", dm.group(1)):
            args = [a for a in re.split(r",(?![^{]*})", dm.group(1)) if a.strip() and not re.match(r"\s*doNotUseGetters\s*=", a)]
            t = t[:dm.start()] + "@EqualsAndHashCode" + (f"({', '.join(a.strip() for a in args)})" if args else "") + t[dm.end():]
            what.append("doNotUseGetters removed")
        n = 0
        def sub(m):
            nonlocal n
            # only fields that take part in equals (not @EqualsAndHashCode.Exclude, not static/transient)
            tail = t[m.end():m.end() + 400]
            decl = re.match(r"(?:\s*@[\w.]+(?:\s*\([^)]*\))?)*\s*(?:private|protected|public)?\s*((?:static|transient|final)\s+)*", tail)
            head = t[max(0, m.start() - 300):m.start()]
            block = head[head.rfind(";") + 1:] + tail[:decl.end() if decl else 0]
            if "EqualsAndHashCode.Exclude" in block or re.search(r"\b(?:static|transient)\b", decl.group(0) if decl else ""):
                return m.group(0)
            n += 1
            return "@Getter(AccessLevel.PROTECTED)"
        new = _GETTER_NONE_RX.sub(sub, t)
        if n:
            what.append(f"{n} field(s) @Getter(AccessLevel.NONE) -> PROTECTED")
        # equals fields without any getter (no class-level @Getter/@Data): Lombok reads those fields directly as well
        missing = _lombok_equals_fields_without_getter(new)
        if missing:
            cm = re.search(r"^([ \t]*)((?:@[\w.]+(?:\s*\([^)]*\))?\s*)*)(?:public\s+|abstract\s+|final\s+)*class\s+\w+", new, re.M)
            if cm:
                new = new[:cm.start(2)] + "@Getter(AccessLevel.PROTECTED)\n" + cm.group(1) + new[cm.start(2):]
                what.append(f"class-level @Getter(AccessLevel.PROTECTED) for {', '.join(missing[:4])}")
        if what:
            if "@Getter(AccessLevel.PROTECTED)" in new:
                new = add_import(add_import(new, "lombok.AccessLevel"), "lombok.Getter")
            if write_if_changed(p, t0, new):
                changes.append(f"{rel(p, root)}: Lombok equals/hashCode now goes through getters ({'; '.join(what)}) - it read fields "
                               f"directly, which are always null on a Hibernate proxy")
    return changes, todo


def _lombok_equals_fields_without_getter(t: str) -> list[str]:
    """Fields a Lombok-generated equals reads directly because they have no getter (class without @Getter/@Data)."""
    tmask = java_code_mask(t)                               # in code: "This class ..." in a Javadoc is no declaration
    cm = re.search(r"\bclass\s+\w+", tmask)
    head = tmask[:cm.start()] if cm else ""
    if re.search(r"@(?:lombok\.)?(?:Data|Value|Getter)\b", head) or not re.search(r"@(?:lombok\.)?EqualsAndHashCode\b", head):
        return []
    ann = re.search(r"@(?:lombok\.)?EqualsAndHashCode\s*(?:\(([^)]*)\))?", head)
    args = t[ann.start(1):ann.end(1)] if ann and ann.group(1) is not None else ""
    only_incl = re.search(r"onlyExplicitlyIncluded\s*=\s*true", args) is not None
    of = re.search(r"\bof\s*=\s*\{?([^}]*)\}?", args)
    exclude = set(re.findall(r'"(\w+)"', (re.search(r"\bexclude\s*=\s*\{?([^}]*)\}?", args) or [None, ""])[1] or ""))
    of_names = set(re.findall(r'"(\w+)"', of.group(1))) if of else None
    body = t[tmask.find("{", cm.end()):]
    out = []
    depth_mask = java_code_mask(body)
    braces = [(b.start(), 1 if b.group() == "{" else -1) for b in re.finditer(r"[{}]", depth_mask)]
    k = depth = 0
    for i, j in _member_prefixes(depth_mask):
        while k < len(braces) and braces[k][0] < i:
            depth, k = depth + braces[k][1], k + 1
        m = _FIELD_TAIL_RX.match(depth_mask, j)
        if not m or depth != 1:
            continue                                     # only fields of the class itself
        pre, name = depth_mask[i:j], m.group(1)          # annotations and modifiers
        if re.search(r"\b(?:static|transient)\b", pre) or "EqualsAndHashCode.Exclude" in pre or "@Getter" in pre:
            continue
        if only_incl and "EqualsAndHashCode.Include" not in pre or of_names is not None and name not in of_names or name in exclude:
            continue
        cap = name[0].upper() + name[1:]
        if not re.search(rf"\b(?:get|is){cap}\s*\(\s*\)", depth_mask):
            out.append(name)
    return out


_ENTITY_CLASSES = '''package {pkg};

import org.hibernate.Hibernate;

/**
 * {marker}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>The entity's real class. On a Hibernate proxy {{@code x.getClass()}} returns the proxy subclass
 * (Quellenhistorie$HibernateProxy$...), which em.find/getReference do not know ("Unable to locate persister");
 * OpenJPA had no proxies. Same generic type as {{@code x.getClass()}}.
 */
public final class EntityClasses {{

    private EntityClasses() {{
    }}

    @SuppressWarnings("unchecked")
    public static <T> Class<? extends T> of(T entity) {{
        return (Class<? extends T>) Hibernate.getClass(entity);
    }}
}}
'''
_LOOKUP_GETCLASS_RX = re.compile(
    r"(\.\s*(?:find|getReference|load|byId|byNaturalId|bySimpleNaturalId|byMultipleIds|entity|managedType)\s*\(\s*)"
    r"((?!this\b)[A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*\s*\(\s*\))*)\s*\.\s*getClass\s*\(\s*\)")


def fix_proxy_getclass_lookups(root: Path, hibernate5: bool = True) -> tuple[list[str], list[str]]:
    """em.find(x.getClass(), id) and similar lookups: on a Hibernate proxy getClass() is the proxy subclass. Hibernate 6/7:
    Hibernate.getClass(x) (generic there); Hibernate 5.6 returns a raw Class, so a small typed EntityClasses.of(x) is
    generated, which the Boot 3 stage turns into Hibernate.getClass(x) again."""
    changes, todo = [], []
    if not hibernate5:
        for p in java_sources(root):
            t = read(p) or ""
            if ".getClass()" not in t and "EntityClasses" not in t or p.name == "EntityClasses.java":
                continue
            new = _LOOKUP_GETCLASS_RX.sub(lambda m: f"{m.group(1)}Hibernate.getClass({re.sub(r'\s+', '', m.group(2))})", t)
            new = re.sub(r"\bEntityClasses\s*\.\s*of\s*\(", "Hibernate.getClass(", new)
            new = re.sub(r"^[ \t]*import\s+[\w.]+\.EntityClasses\s*;[ \t]*\n", "", new, flags=re.M)
            if new != t:
                new = add_import(new, "org.hibernate.Hibernate")
                write_file(p, new)
                changes.append(f"{rel(p, root)}: entity class of a possible Hibernate proxy -> Hibernate.getClass(x)")
        for h in [p for p in java_sources(root, main_only=True) if p.name == "EntityClasses.java"]:
            if "Hibernate.getClass" in (read(h) or "") and not any(re.search(r"\bEntityClasses\b", read(q) or "")
                                                                  for q in java_sources(root) if q != h):
                h.unlink()
                changes.append(f"{rel(h, root)}: removed - Hibernate.getClass(x) is generic on Hibernate 6/7")
        return changes, todo
    hits = []
    for p in java_sources(root):
        t = read(p) or ""
        if ".getClass()" in t and _LOOKUP_GETCLASS_RX.search(t):
            hits.append((p, t))
    if not hits:
        return changes, todo
    existing = [p for p in java_sources(root, main_only=True) if p.name == "OpenJpaSemanticsIntegrator.java"]
    found = _persistence_module(root)
    if existing:
        pkg = (re.search(r"^\s*package\s+([\w.]+)\s*;", read(existing[0]) or "", re.M) or [None, None])[1]
        src_dir = existing[0].parent
    elif found:
        mod, pkg = found
        src_dir = mod / "src/main/java" / Path(*pkg.split("."))
    else:
        return changes, todo
    helper = src_dir / "EntityClasses.java"
    text = organize_imports(_ENTITY_CLASSES.format(pkg=pkg, marker=SEMANTICS_MARKER))
    c_, t_ = write_generated(helper, text, root, "EntityClasses.of(x) - the real entity class, also for Hibernate proxies",
                             [("EntityClasses.of(x) via Hibernate.getClass", r"Hibernate\.getClass")])
    changes += c_
    todo += t_
    for p, t in hits:
        n = 0
        def sub(m):
            nonlocal n
            n += 1
            return f"{m.group(1)}EntityClasses.of({re.sub(r'\s+', '', m.group(2))})"
        new = _LOOKUP_GETCLASS_RX.sub(sub, t)
        if not re.search(rf"^\s*package\s+{re.escape(pkg)}\s*;", new, re.M):
            new = add_import(new, f"{pkg}.EntityClasses")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {n} lookup(s) with x.getClass() -> EntityClasses.of(x) (Hibernate proxies: "
                           f"getClass() is the proxy subclass - 'Unable to locate persister')")
    return changes, todo


# --------------------------------------------------------------------------- #
# createNativeQuery(sql, Long.class): a simple type as result class. OpenJPA and Hibernate 6/7 return that type (with
# conversion: SMALLINT -> Long); Hibernate 5.6 only takes entity classes there ("Unknown entity: java.lang.Long").
# --------------------------------------------------------------------------- #
_SCALAR_TYPES = ("Long", "Integer", "Short", "Byte", "Double", "Float", "Boolean", "Character", "String", "BigDecimal",
                 "BigInteger", "Date", "Timestamp", "Time", "LocalDate", "LocalDateTime", "LocalTime", "OffsetDateTime")
_SCALAR_CLASS_RX = re.compile(r"^\s*(?:(?:java\.(?:lang|math|time|util|sql))\.)?(" + "|".join(_SCALAR_TYPES) + r")\.class\s*$")

_NATIVE_QUERIES = """package {pkg};

import java.math.BigDecimal;
import java.math.BigInteger;
import java.sql.Timestamp;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.util.List;
import javax.persistence.EntityManager;
import javax.persistence.Query;
import org.hibernate.transform.ResultTransformer;

/**
 * {marker}. spring-migrate keeps this file up to date (also without this line).
 *
 * <p>{{@code createNativeQuery(sql, Long.class)}} with a simple type as result class: OpenJPA (and Hibernate 6/7) return
 * that type and convert the column value (SMALLINT -> Long, ...); Hibernate 5.6 only accepts entity classes there
 * ("Unknown entity: java.lang.Long"). Used only while the project runs on Hibernate 5.6 - the Spring Boot 3 stage of
 * spring-migrate turns the calls back into {{@code createNativeQuery(sql, X.class)}} and removes this class.
 */
public final class NativeQueries {{

    private NativeQueries() {{
    }}

    public static Query create(EntityManager entityManager, String sql, Class<?> type) {{
        Query query = entityManager.createNativeQuery(sql);
        query.unwrap(org.hibernate.query.Query.class).setResultTransformer(new ResultTransformer() {{
            @Override
            public Object transformTuple(Object[] tuple, String[] aliases) {{
                return convert(tuple.length == 0 ? null : tuple[0], type);
            }}

            @Override
            @SuppressWarnings("rawtypes")
            public List transformList(List list) {{
                return list;
            }}
        }});
        return query;
    }}

    static Object convert(Object value, Class<?> type) {{
        if (value == null || type.isInstance(value)) {{
            return value;
        }}
        if (value instanceof Number) {{
            Number n = (Number) value;
            if (type == Long.class) {{
                return n.longValue();
            }} else if (type == Integer.class) {{
                return n.intValue();
            }} else if (type == Short.class) {{
                return n.shortValue();
            }} else if (type == Byte.class) {{
                return n.byteValue();
            }} else if (type == Double.class) {{
                return n.doubleValue();
            }} else if (type == Float.class) {{
                return n.floatValue();
            }} else if (type == BigDecimal.class) {{
                return new BigDecimal(n.toString());
            }} else if (type == BigInteger.class) {{
                return new BigDecimal(n.toString()).toBigInteger();
            }} else if (type == Boolean.class) {{
                return n.intValue() != 0;
            }}
        }}
        if (type == String.class) {{
            return value.toString();
        }}
        if (type == Character.class && value instanceof String && ((String) value).length() == 1) {{
            return ((String) value).charAt(0);
        }}
        if (value instanceof Timestamp && type == LocalDateTime.class) {{
            return ((Timestamp) value).toLocalDateTime();
        }}
        if (value instanceof java.sql.Date && type == LocalDate.class) {{
            return ((java.sql.Date) value).toLocalDate();
        }}
        if (value instanceof java.util.Date && type == LocalDate.class) {{
            return new java.sql.Date(((java.util.Date) value).getTime()).toLocalDate();
        }}
        return value;
    }}
}}
"""


def _nq_skip_literal(text: str, i: int) -> int:
    """Index after the string/char literal, text block or comment that starts at i (or i when none starts there)."""
    if text.startswith('"""', i):
        j = text.find('"""', i + 3)
        while j > 0 and text[j - 1] == "\\":
            j = text.find('"""', j + 1)
        return len(text) if j < 0 else j + 3
    if text[i] in "\"'":
        q, j = text[i], i + 1
        while j < len(text) and text[j] != q:
            j += 2 if text[j] == "\\" else 1
        return j + 1
    if text.startswith("//", i):
        j = text.find("\n", i)
        return len(text) if j < 0 else j
    if text.startswith("/*", i):
        j = text.find("*/", i + 2)
        return len(text) if j < 0 else j + 2
    return i


def _nq_call_args(text: str, open_paren: int) -> tuple[list[str], int] | None:
    """Top-level arguments of the call whose '(' is at open_paren, and the index of its ')'."""
    depth, i, start, args = 0, open_paren, open_paren + 1, []
    while i < len(text):
        j = _nq_skip_literal(text, i)
        if j != i:
            i = j
            continue
        c = text[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                args.append(text[start:i])
                return args, i
        elif c == "," and depth == 1:
            args.append(text[start:i])
            start = i + 1
        i += 1
    return None


def _nq_receiver_start(text: str, dot: int) -> int | None:
    """Start of the expression before '.method(' at dot: identifiers, '.', '()' calls (entityManager, this.em, getEm())."""
    i = dot - 1
    while i >= 0 and text[i].isspace():
        i -= 1
    start = None
    while i >= 0:
        if text[i] == ")":
            depth = 0
            while i >= 0:
                depth += text[i] == ")"
                depth -= text[i] == "("
                if depth == 0:
                    break
                i -= 1
            i -= 1
        if i < 0 or not (text[i].isalnum() or text[i] in "_$"):
            return start
        while i >= 0 and (text[i].isalnum() or text[i] in "_$"):
            i -= 1
        start = i + 1
        k = i
        while k >= 0 and text[k].isspace():
            k -= 1
        if k >= 0 and text[k] == ".":
            i = k - 1
            while i >= 0 and text[i].isspace():
                i -= 1
            continue
        return start
    return start


def _nq_helper_location(root: Path) -> tuple[Path, str] | None:
    existing = [p for p in java_sources(root, main_only=True) if p.name == "OpenJpaSemanticsIntegrator.java"]
    if existing:
        pkg = (re.search(r"^\s*package\s+([\w.]+)\s*;", read(existing[0]) or "", re.M) or [None, None])[1]
        return (existing[0].parent, pkg) if pkg else None
    found = _persistence_module(root)
    if found:
        mod, pkg = found
        return mod / "src/main/java" / Path(*pkg.split(".")), pkg
    return None


def fix_native_scalar_queries(root: Path, hibernate5: bool) -> tuple[list[str], list[str]]:
    """Hibernate 5.6: xxx.createNativeQuery(sql, Long.class) -> NativeQueries.create(xxx, sql, Long.class) (OpenJPA's
    result). Hibernate 6/7 do this themselves: the calls are turned back and the helper is removed."""
    changes, todo = [], []
    loc = _nq_helper_location(root)
    helper_name = "NativeQueries"
    if hibernate5:
        edits = []
        for p in java_sources(root):
            t = read(p) or ""
            if "createNativeQuery" not in t or p.name == helper_name + ".java":
                continue
            out, pos, n = [], 0, 0
            for m in re.finditer(r"\.\s*createNativeQuery\s*\(", t):
                if m.start() < pos:
                    continue
                parsed = _nq_call_args(t, m.end() - 1)
                if not parsed or len(parsed[0]) != 2 or not _SCALAR_CLASS_RX.match(parsed[0][1]):
                    continue
                rs = _nq_receiver_start(t, m.start())
                if rs is None or rs < pos:
                    todo.append(f"{rel(p, root)}:{t.count(chr(10), 0, m.start()) + 1}: createNativeQuery(sql, "
                                f"{parsed[0][1].strip()}) - Hibernate 5.6 only takes entity classes there; use {helper_name}.create")
                    continue
                args, close = parsed
                out.append(t[pos:rs] + f"{helper_name}.create({t[rs:m.start()].strip()}, {args[0].strip()}, {args[1].strip()})")
                pos, n = close + 1, n + 1
            if n:
                edits.append((p, t, "".join(out) + t[pos:], n))
        if not edits:
            return changes, todo
        if not loc:
            todo.append("createNativeQuery(sql, <simple type>.class) is used, but no package for the generated helper was found")
            return changes, todo
        src_dir, pkg = loc
        c_, t_ = write_generated(src_dir / f"{helper_name}.java", organize_imports(_NATIVE_QUERIES.format(pkg=pkg, marker=SEMANTICS_MARKER)),
                                 root, "createNativeQuery(sql, Long.class) like OpenJPA on Hibernate 5.6")
        changes += c_
        todo += t_
        for p, t, new, n in edits:
            if not re.search(rf"^\s*package\s+{re.escape(pkg)}\s*;", new, re.M):
                new = add_import(new, f"{pkg}.{helper_name}")
            if write_if_changed(p, t, new):
                changes.append(f"{rel(p, root)}: {n} createNativeQuery(sql, <simple type>.class) -> {helper_name}.create(...) "
                               f"(Hibernate 5.6 takes only entity classes there; OpenJPA returned that type)")
        return changes, todo
    # Hibernate 6/7: back to the plain call
    for p in java_sources(root):
        t = read(p) or ""
        if f"{helper_name}.create" not in t or p.name == helper_name + ".java":
            continue
        out, pos, n = [], 0, 0
        for m in re.finditer(rf"\b{helper_name}\s*\.\s*create\s*\(", t):
            parsed = _nq_call_args(t, m.end() - 1)
            if not parsed or len(parsed[0]) != 3:
                continue
            args, close = parsed
            out.append(t[pos:m.start()] + f"{args[0].strip()}.createNativeQuery({args[1].strip()}, {args[2].strip()})")
            pos, n = close + 1, n + 1
        if n:
            new = "".join(out) + t[pos:]
            new = re.sub(rf"^[ \t]*import\s+[\w.]+\.{helper_name}\s*;[ \t]*\n", "", new, flags=re.M)
            if write_if_changed(p, t, new):
                changes.append(f"{rel(p, root)}: {n} {helper_name}.create(...) -> createNativeQuery(sql, X.class) "
                               f"(Hibernate 6/7 return the simple type themselves)")
    for h in [p for p in java_sources(root, main_only=True) if p.name == helper_name + ".java"]:
        body = read(h) or ""
        used = any(re.search(rf"\b{helper_name}\b", read(q) or "") for q in java_sources(root) if q != h)
        if not used and ("createNativeQuery(sql, Long.class)" in body or SEMANTICS_MARKER in body):
            h.unlink()
            changes.append(f"{rel(h, root)}: removed (not needed on Hibernate 6/7)")
    return changes, todo



# --------------------------------------------------------------------------- #
# Early persist: persist()/save*() first, the entity filled afterwards. OpenJPA wrote the values it had at flush; Hibernate
# takes the state at persist() (and rejects missing NOT NULL values right there). The Hibernate way is to persist a
# filled entity - so the call is moved behind the code that fills it, where that is provably safe; the rest is reported.
# --------------------------------------------------------------------------- #
_PERSIST_OPS = ("persist", "save", "saveAndFlush", "saveAll", "saveAllAndFlush")
_FLUSHING_OPS = ("saveAndFlush", "saveAllAndFlush")
_STMT_KEYWORDS = ("if", "for", "while", "switch", "try", "synchronized", "do")


# The literals and comments _nq_skip_literal skips, as one regular expression (same spans: a text block ends at the first
# """ without a backslash before it, a string or char literal at its unescaped quote, each one at the end of the text
# when it is not closed) - the per-character scan took most of a large project's fix time.
_LITERAL_RX = re.compile(r'"""(?:[\s\S]*?(?<!\\)"""|[\s\S]*)'
                         r'|"(?:\\[\s\S]?|[^"\\])*"?'
                         r"|'(?:\\[\s\S]?|[^'\\])*'?"
                         r'|//[^\n]*'
                         r'|/\*(?:[\s\S]*?\*/|[\s\S]*)')


def _blank(m: "re.Match") -> str:
    s = m.group(0)
    return " " * len(s) if "\n" not in s else "\n".join(" " * len(x) for x in s.split("\n"))


def java_code_mask(text: str) -> str:
    """The source with string/char literals, text blocks and comments blanked out (same length, newlines kept)."""
    return _LITERAL_RX.sub(_blank, text)


_CLOSES: list = [(None, None)]     # (masked source, its bracket pairs) of the latest _match_close calls


def _match_close(mask: str, i: int) -> int:
    """Index of the bracket closing the one at i ('(', '[' or '{'), in masked source; the last index when it is never
    closed. Never smaller than i: without an opening bracket at i (source that does not compile, or a scan that took a
    wrong turn) it returns i, so callers that continue after the result still move forward. From the second call on the
    same source all pairs come from one pass: walking to the end for each of thousands of brackets that are never closed
    took quadratic time."""
    if not 0 <= i < len(mask) or mask[i] not in "([{":
        return max(i, 0)
    src, pairs = _CLOSES[0]
    if src is mask:
        if pairs is None:
            pairs = {p[0]: _bracket_closes(mask, p) for p in ("()", "[]", "{}")}
            _CLOSES[0] = (mask, pairs)
        return pairs[mask[i]].get(i, len(mask) - 1)
    _CLOSES[0] = (mask, None)
    opening, closing = mask[i], {"(": ")", "[": "]", "{": "}"}[mask[i]]
    depth = 0
    for j in range(i, len(mask)):
        if mask[j] == opening:
            depth += 1
        elif mask[j] == closing:
            depth -= 1
            if depth == 0:
                return j
    return len(mask) - 1


def _skip_ws(mask: str, i: int, end: int) -> int:
    end = min(end, len(mask))
    while i < end and mask[i].isspace():
        i += 1
    return i


def _word_at(mask: str, i: int) -> str:
    m = re.match(r"[A-Za-z_$][\w$]*", mask[i:i + 40])
    return m.group(0) if m and (i == 0 or not (mask[i - 1].isalnum() or mask[i - 1] in "_$.")) else ""


def _statement_end(mask: str, i: int, end: int) -> int:
    """End (exclusive) of the Java statement starting at i."""
    while True:                                  # an else-if chain loops here: no recursion per branch
        if i >= min(end, len(mask)):
            return i
        if mask[i] == "{":
            return _match_close(mask, i) + 1
        kw = _word_at(mask, i)
        if kw not in _STMT_KEYWORDS:
            break
        j = _skip_ws(mask, i + len(kw), end)
        if kw == "do":
            j = _skip_ws(mask, _statement_end(mask, j, end), end)          # body, then while (...);
            j = _skip_ws(mask, j + len("while"), end)
            j = _match_close(mask, j) + 1
            return mask.find(";", j, end) + 1 or end
        if kw == "try":
            if j < end and mask[j] == "(":
                j = _skip_ws(mask, _match_close(mask, j) + 1, end)
            j = _match_close(mask, j) + 1
            while True:
                k = _skip_ws(mask, j, end)
                w = _word_at(mask, k)
                if w == "catch":
                    k = _skip_ws(mask, k + 5, end)
                    k = _skip_ws(mask, _match_close(mask, k) + 1, end)
                    j = _match_close(mask, k) + 1
                elif w == "finally":
                    k = _skip_ws(mask, k + 7, end)
                    j = _match_close(mask, k) + 1
                else:
                    return j
        if j < end and mask[j] == "(":
            j = _skip_ws(mask, _match_close(mask, j) + 1, end)
        if kw == "switch":
            return _match_close(mask, j) + 1
        j = _statement_end(mask, j, end) if j < end else end
        if kw == "if":
            k = _skip_ws(mask, j, end)
            if _word_at(mask, k) == "else":
                i = _skip_ws(mask, k + 4, end)
                continue
        return j
    depth = 0
    for j in range(i, end):
        c = mask[j]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == ";" and depth == 0:
            return j + 1
    return end


def _compound_parts(mask: str, s: int, e: int):
    """Headers (conditions, catch clauses, ...) and bodies (block or single statement) of a compound statement."""
    heads, bodies = [], []
    i = s
    while i < e:
        i = _skip_ws(mask, i, e)
        if i >= e:
            break
        if mask[i] == "{":
            c = _match_close(mask, i)
            bodies.append((i, c, True))
            i = c + 1
            continue
        w = _word_at(mask, i)
        if w in _STMT_KEYWORDS or w in ("else", "catch", "finally"):
            h0 = i
            i = _skip_ws(mask, i + len(w), e)
            if w == "else" and _word_at(mask, i) == "if":
                i = _skip_ws(mask, i + 2, e)
            if i < e and mask[i] == "(":
                i = _match_close(mask, i) + 1
            heads.append((h0, i))
            i = _skip_ws(mask, i, e)
            if i < e and mask[i] != "{" and _word_at(mask, i) not in _STMT_KEYWORDS:
                j = _statement_end(mask, i, e)
                bodies.append((i, j, False))
                i = j
            elif i < e and _word_at(mask, i) in _STMT_KEYWORDS:
                j = _statement_end(mask, i, e)
                bodies.append((i, j, False))
                i = j
            continue
        if w == "while":                                  # do { } while (...);
            h0 = i
            i = _skip_ws(mask, i + 5, e)
            if i < e and mask[i] == "(":
                i = _match_close(mask, i) + 1
            heads.append((h0, i))
            continue
        i += 1
    return heads, bodies


def _block_statements(mask: str, start: int, end: int) -> list[tuple[int, int]]:
    out, i = [], _skip_ws(mask, start, end)
    while i < end:
        e = max(_statement_end(mask, i, end), i + 1)
        out.append((i, e))
        i = _skip_ws(mask, e, end)
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _repo_receiver(text_mask: str, recv: str) -> bool:
    name = re.sub(r"^this\s*\.\s*|\s*\(\s*\)$", "", recv)
    if re.search(r"repo|dao|entitymanager|^em$|session", name, re.I):
        return True
    decl = re.search(rf"\b([\w.]+)(?:<[^;=()]*>)?\s+{re.escape(name)}\s*[;=,)]", text_mask)
    return bool(decl and re.search(r"(?:Repository|Repo|Dao|EntityManager|Session)$", decl.group(1)))


_PERSIST_STMT = re.compile(
    r"^(?:(?P<decl>(?:final )?[\w.]+(?:<.*>)?(?:\[\])? )?(?P<lhs>[\w$]+) ?= ?)?"
    r"(?P<recv>(?:this ?\. ?)?[\w$]+(?: ?\( ?\))?) ?\. ?(?P<op>" + "|".join(_PERSIST_OPS) + r") ?\( ?(?P<arg>[\w$]+) ?\) ?;$")
_GUARDED_PERSIST = re.compile(r"^if ?\( ?(?P<v>[\w$]+) ?\. ?getId ?\( ?\) ?== ?null ?\) ?(?:\{ ?(?P<a>.*;) ?\}|(?P<b>.*;))$")


def _persist_unit(stmt_norm: str, file_mask: str, receivers: dict | None = None):
    """(var, alias, op, kind) when the statement persists one variable (also 'if (x.getId() == null) repo.save(x);').
    receivers: the caller's record of what _repo_receiver said per receiver (it searches the whole file)."""
    inner, kind = stmt_norm, "plain"
    g = _GUARDED_PERSIST.match(stmt_norm)
    if g:
        inner, kind = (g.group("a") or g.group("b")).strip(), "guarded"
    m = _PERSIST_STMT.match(inner)
    if not m or (kind == "guarded" and m.group("arg") != g.group("v")):
        return None
    if m.group("op") != "persist":
        recv = m.group("recv")
        ok = receivers.get(recv) if receivers is not None else None
        if ok is None:
            ok = _repo_receiver(file_mask, recv)
            if receivers is not None:
                receivers[recv] = ok
        if not ok:
            return None
    return m.group("arg"), m.group("lhs"), m.group("op"), kind, bool(m.group("decl"))


@functools.lru_cache(maxsize=4096)
def _rx(pattern: str) -> "re.Pattern[str]":
    """re.compile with room for more patterns than re's own cache (512): the early-persist checks build patterns per
    variable name, and with the hundreds of names of a method that seeds data, re compiled them again on every use."""
    return re.compile(pattern)


def _uses(code: str, v: str) -> bool:
    return bool(_rx(rf"(?<![\w$.]){re.escape(v)}\b").search(code)) or bool(_rx(rf"\bthis\s*\.\s*{re.escape(v)}\b").search(code))


_BARRIER = re.compile(r"\.\s*(?:flush|saveAndFlush|saveAllAndFlush|executeUpdate|persist|merge|save|saveAll|remove|delete"
                      r"|deleteAll|deleteById|refresh|lock|detach|clear)\s*\(|^(?:return|throw|break|continue)\b")
_QUERY = re.compile(r"\.\s*(?:createQuery|createNativeQuery|createNamedQuery|find\w*|get\w*By\w*|load\w*By\w*|query\w*|count\w*"
                    r"|exists\w*|getReference\w*|getById)\s*\(")
_WORD_RX = re.compile(r"\w+")


def _between_words(mask: str, p: int) -> bool:
    """p does not split a word (\\w+, as _WORD_RX finds words)."""
    return not (0 < p < len(mask) and _WORD_RX.fullmatch(mask, p - 1, p + 1))


def _names(names) -> dict[str, int]:
    """Variable names without repeats, in order: name -> position (what _classify and _among take)."""
    out: dict[str, int] = {}
    for n in names:
        out.setdefault(n, len(out))
    return out


def _among(code: str, names: dict[str, int], words=None) -> list[str]:
    """The names that code can mention as names of their own, in their order: at least every name the exact checks then
    confirm (a name without $ that code uses is one of its words). Found through the words of code instead of by trying
    each name: a method that seeds data saves hundreds of entities, and every statement after a save was tried with all
    the names collected so far - cubic in the number of saves."""
    if words is None:
        words = frozenset(_WORD_RX.findall(code))
    found = [w for w in words if w in names] if len(words) < len(names) else [w for w in names if w in words]
    if "$" in code:                                   # \w+ splits a name with a $ (rare): those are checked one by one
        found += [w for w in names if "$" in w and w in code]
    return sorted(found, key=names.__getitem__) if len(found) > 1 else found


class _Statements:
    """What the statements of one masked source are, as far as it does not depend on the variables asked about - worked
    out once per statement: every persist of a block looks at all the statements after it."""

    def __init__(self, mask: str, file_mask: str | None = None):
        self.mask, self.file_mask = mask, file_mask or mask
        self._facts: dict = {}
        self._blocks: dict = {}
        self._parts: dict = {}
        self._units: dict = {}
        self._receivers: dict = {}
        self.classified: dict = {}
        self._changes: dict = {}
        self._sound: dict = {}

    def facts(self, s: int, e: int) -> tuple:
        """(code, code with normalised whitespace, its words, a barrier?, a query?)"""
        f = self._facts.get((s, e))
        if f is None:
            code = self.mask[s:e]
            norm = _norm(code)
            f = self._facts[(s, e)] = (code, norm, frozenset(_WORD_RX.findall(code)), bool(_BARRIER.search(norm)),
                                       bool(_QUERY.search(norm)))
        return f

    def block(self, s: int, e: int) -> list[tuple[int, int]]:
        b = self._blocks.get((s, e))
        if b is None:
            b = self._blocks[(s, e)] = _block_statements(self.mask, s, e)
        return b

    def parts(self, s: int, e: int):
        p = self._parts.get((s, e))
        if p is None:
            p = self._parts[(s, e)] = _compound_parts(self.mask, s, e)
        return p

    def unit(self, s: int, e: int):
        """_persist_unit of the statement: one starts like a name (or 'if', 'this') and every persist operation has 'save'
        or 'persist' in its name - checked without copying the statement (a block that is never closed runs to the end)."""
        if (s, e) not in self._units:
            c = self.mask[s:s + 1]
            self._units[(s, e)] = _persist_unit(self.facts(s, e)[1], self.file_mask, self._receivers) \
                if (c.isalnum() or c in ("_", "$", ".")) and (self.mask.find("save", s, e) >= 0 or self.mask.find("persist", s, e) >= 0) \
                else None
        return self._units[(s, e)]

    def kids(self, s: int, e: int) -> list[tuple[int, int]]:
        """The statements in the bodies of a compound statement, in order (what _classify_named looks at)."""
        if self.mask[s:s + 1] != "{" and _word_at(self.mask, s) not in _STMT_KEYWORDS:
            return []
        out: list[tuple[int, int]] = []
        for b0, b1, block in self.parts(s, e)[1]:
            out += self.block(b0 + 1, b1) if block else [(b0, b1)]
        return out

    def sound(self, s: int, e: int) -> bool:
        """Classifying the statement reads nothing but its own words: every statement in its bodies lies inside it and
        begins and ends between words, down to the innermost. Braces that do not match (code that does not compile) can
        let a body run past the statement - then _classify must not answer from the names the statement mentions.
        Worked out without recursion: thousands of unclosed braces nest that deep."""
        todo = [(s, e)]
        while todo:
            x, y = todo[-1]
            if (x, y) in self._sound:
                todo.pop()
                continue
            kids = self.kids(x, y)
            if not all(x < a and b <= y and _between_words(self.mask, a) and _between_words(self.mask, b) for a, b in kids):
                self._sound[(x, y)] = False
                todo.pop()
                continue
            pending = [k for k in kids if k not in self._sound]     # each lies inside x..y and starts after x: no cycle
            if pending:
                todo += pending
                continue
            self._sound[(x, y)] = all(self._sound[k] for k in kids)
            todo.pop()
        return self._sound[(s, e)]

    def changes(self, s: int, e: int, names: list[str]) -> bool:
        """The statement sets a field of one of names (x.setY(...), x.y = ...)."""
        key = (s, e, *names)
        r = self._changes.get(key)
        if r is None:
            code = self.facts(s, e)[0]
            r = self._changes[key] = any(_rx(rf"\b{re.escape(w)}\s*\.\s*(?:set\w+\s*\(|[\w$]+\s*=[^=])").search(code)
                                         for w in names)
        return r


def _classify(mask: str, s: int, e: int, vs, flushing: bool, st: _Statements | None = None) -> tuple[str, str]:
    """('neutral'|'mutation'|'read'|'barrier'|'stop', reason) for one statement after the persist of vs (names, see
    _names). st: what is already known about the statements of mask. The answer depends only on the names of vs that the
    statement mentions, in their order - it is kept per statement and those names: every persist of a block asks about
    the statements after it."""
    if not isinstance(vs, dict):
        vs = _names(sorted(vs))
    st = st or _Statements(mask)
    if not st.sound(s, e):                         # braces that do not match: a body runs past the statement
        return _classify_named(mask, s, e, vs, flushing, st)
    code, _, words, _, _ = st.facts(s, e)
    named = _among(code, vs, words)
    key = (s, e, flushing, *named)
    r = st.classified.get(key)
    if r is None:
        r = st.classified[key] = _classify_named(mask, s, e, _names(named), flushing, st)
    return r


def _classify_named(mask: str, s: int, e: int, vs: dict[str, int], flushing: bool, st: _Statements) -> tuple[str, str]:
    code, norm, words, barrier, query = st.facts(s, e)
    hit = [v for v in vs if _uses(code, v)]
    kw = _word_at(mask, s)
    if not hit:
        if barrier:
            return "barrier", norm[:80]
        if flushing and query:
            return "barrier", "query after " + "saveAndFlush: " + norm[:60]
        return "neutral", ""
    for v in hit:
        if _rx(rf"\b{re.escape(v)}\s*\.\s*getId\s*\(").search(code):
            return "stop", f"{v}.getId() is read"
    if mask[s] == "{" or kw in _STMT_KEYWORDS:
        heads = st.parts(s, e)[0]
        for h0, h1 in heads:
            head = mask[h0:h1]
            used = [v for v in hit if _uses(head, v)]
            reads_only = all(not _uses(_rx(rf"\b{re.escape(v)}\s*\.\s*(?:get|is|has)(?!Id\b)\w*\s*\(").sub("", head), v) for v in used)
            if used and not reads_only:
                return "stop", _norm(head)[:80]
        kinds = set()
        for (x, y) in st.kids(s, e):
            k, why = _classify(mask, x, y, vs, flushing, st)
            if k in ("stop", "barrier"):
                return "stop", why
            kinds.add(k)
        return ("mutation" if "mutation" in kinds else "read"), ""
    for v in hit:
        ve = re.escape(v)
        if _rx(rf"^(?:this ?\. ?)?{ve} ?\. ?(?:add|remove|put|clear)\w* ?\(.*\) ?;$").match(norm) \
                or _rx(rf"^(?:this ?\. ?)?{ve} ?\. ?(?:get|is)\w+ ?\( ?\) ?\. ?(?:add|addAll|put|putAll|remove|removeAll|removeIf|set|clear) ?\(.*\) ?;$").match(norm):
            # collections: Hibernate writes them at flush with their content then - not an early-persist problem
            last = re.search(r"\. ?[\w$]+ ?\(((?:[^()]|\([^()]*\))*)\) ?;$", norm)
            value = last.group(1) if last else norm
            if any(_rx(rf"[\w$]+ ?\([^)]*\b{re.escape(w)}\b(?! ?\. ?(?:get|is|has))").search(value) for w in _among(value, vs)):
                return "stop", f"{v} passed on: {norm[:70]}"
            return "read", ""
        m_set = _rx(rf"^(?:this ?\. ?)?{ve} ?\. ?set\w* ?\((.*)\) ?;$").match(norm)
        m_fld = _rx(rf"^(?:this ?\. ?)?{ve} ?\. ?[\w$]+ ?= ?([^=].*);$").match(norm)
        if m_set or m_fld:
            value = (m_set or m_fld).group(1)
            if any(_rx(rf"[\w$]+ ?\([^)]*\b{re.escape(w)}\b(?! ?\. ?(?:get|is|has))").search(value) for w in _among(value, vs)):
                return "stop", f"{v} passed on: {norm[:70]}"
            return "mutation", ""
    if (re.match(r"^[\w$]+(?: ?\. ?get\w+ ?\( ?\))? ?\. ?(?:set|add)\w* ?\( ?[\w$]+ ?\) ?;$", norm) and
            any(_rx(rf"\( ?{re.escape(v)} ?\) ?;$").search(norm) for v in hit)) or \
            any(_rx(rf"^(?:this ?\. ?)?[\w$]+ ?\. ?[\w$]+ ?= ?{re.escape(v)} ?;$").match(norm) for v in hit):
        return "read", ""                                  # association: another object now references the entity
    others = re.sub(r"\b([\w$]+) ?\. ?(?:get|is|has)(?!Id\b)\w* ?\(", lambda m: "" if m.group(1) in vs else m.group(0), norm)
    if not any(_uses(others, v) for v in hit):
        return "read", ""                                  # only reads its getters
    return "stop", f"{hit[0]} passed on: {norm[:70]}"


def _saveall_elements(mask: str, stmts, k: int, lst: str, st: _Statements | None = None) -> set[str]:
    els = set()
    for (s, e) in stmts[:k]:
        n = st.facts(s, e)[1] if st else _norm(mask[s:e])
        m = _rx(rf"^{re.escape(lst)} ?\. ?add ?\( ?([\w$]+) ?\) ?;$").match(n)
        if m:
            els.add(m.group(1))
        m = _rx(rf"^(?:final )?[\w.<>?, ]+ {re.escape(lst)} ?= ?(?:new [\w.<>]+ ?\( ?)?(?:List\.of|Arrays\.asList|Set\.of) ?\((.*)\)(?: ?\))? ?;$").match(n)
        if m:
            els |= set(re.findall(r"\b([a-z_$][\w$]*)\b", m.group(1)))
    return els


class _Mentions:
    """For the statements of one block: the last one that mentions a name (as _among finds names), and whether a save
    that could be wired to an earlier one (see analyze_early_persists) of a name used after it is still ahead."""

    def __init__(self, st: _Statements, stmts: list[tuple[int, int]]):
        self.st, self.stmts = st, stmts
        self.words: dict[str, int] = {}
        self.wild = -1                                 # the last statement that can read past its words (st.sound)
        for j, (x, y) in enumerate(stmts):
            for w in st.facts(x, y)[2]:
                self.words[w] = j
            if not st.sound(x, y):
                self.wild = j
        self.live = [False] * (len(stmts) + 1)
        for j in range(len(stmts) - 1, -1, -1):
            u = st.unit(*stmts[j])
            self.live[j] = self.live[j + 1] or bool(
                u and u[2] not in ("saveAll", "saveAllAndFlush") and u[3] == "plain" and not u[1]
                and u[2] not in _FLUSHING_OPS and self.last(u[0]) > j)

    def last(self, name: str) -> int:
        """Taken as mentioned by the last statement that can read past its words, too."""
        if "$" not in name:
            return max(self.words.get(name, -1), self.wild)
        return max([j for j, (x, y) in enumerate(self.stmts) if name in self.st.facts(x, y)[0]] + [self.wild])


def _persist_scan(mask: str, st: _Statements, stmts: list[tuple[int, int]], mentions: _Mentions, k: int, unit, known: dict):
    """What follows the save stmts[k] (unit: its _persist_unit), up to where that is settled: (index of the last statement
    that fills it, (index, reason) of the first that needs it persisted, whether it is filled after that, group, gi, vs,
    vi) - group[gi:] the saves wired to it (itself first), vs the names from position vi on. A save wired in where none of
    the names before it is mentioned any more (and this save does not flush) goes on from there exactly as its own scan
    would: that scan is noted in known, sharing group and vs - in a method that seeds data with each entity referring to
    the one before, every save otherwise scanned to the end of the method."""
    s, e = stmts[k]
    v, lhs, op, kind, decl = unit
    vs = _names([v, lhs] if lhs else [v])
    if op in ("saveAll", "saveAllAndFlush"):
        for w in sorted(_saveall_elements(mask, stmts, k, v, st)):
            vs.setdefault(w, len(vs))
    vs_last = max(mentions.last(w) for w in vs)
    flushing = op in _FLUSHING_OPS
    last_mut, stop, later_mut = None, None, False
    group = [(s, e)]
    marks: list[tuple[int, int, int]] = []
    for j in range(k + 1, len(stmts)):
        if j > vs_last and (stop is not None or not mentions.live[j]):
            break                                     # nothing after names vs (or wires in a name used later): settled
        x, y = stmts[j]
        if stop is not None:                          # from here on only a later change of vs matters
            code, _, words, _, _ = st.facts(x, y)
            if st.changes(x, y, _among(code, vs, words)):
                later_mut = True
                break
            continue
        cls, why = _classify(mask, x, y, vs, flushing, st)
        other = st.unit(x, y) if cls in ("barrier", "stop") else None
        if other and other[2] not in ("saveAll", "saveAllAndFlush") and other[3] == "plain" and not other[1] \
                and other[0] not in vs and other[2] not in _FLUSHING_OPS:
            if not flushing and vs_last <= j:         # the rest is the scan of that save
                marks.append((j, len(group), len(vs)))
            vs.setdefault(other[0], len(vs))          # wired together: persist both once both are filled
            vs_last = max(vs_last, mentions.last(other[0]))
            group.append((x, y))
            continue
        if cls == "mutation":
            last_mut = j
        elif cls in ("stop", "barrier"):
            stop = (j, why)
    for j, gi, vi in marks:                           # that save's part: group[gi:], the names from position vi on
        known.setdefault(j, (last_mut if last_mut is not None and last_mut > j else None, stop, later_mut, group, gi, vs, vi))
    return last_mut, stop, later_mut, group, 0, vs, 0


def analyze_early_persists(text: str, file_mask: str | None = None, first_fix_only: bool = False):
    """[(kind, start, end, var, op, detail, move_after)] for one Java file: 'fix' units that can move behind position
    move_after, and 'report' units whose filling continues past something that needs the persisted entity.
    first_fix_only: per block only up to its first fix (what the fixer moves next), no reports after it."""
    mask = java_code_mask(text)
    st = _Statements(mask, file_mask)
    closes = _bracket_closes(mask, "{}")
    found = []
    for bm in re.finditer(r"\{", mask):
        b0 = bm.start()
        stmts = st.block(b0 + 1, closes.get(b0, len(mask) - 1))
        mentions = None
        known: dict[int, tuple] = {}                  # save -> its scan, read off the scan of an earlier save
        for k, (s, e) in enumerate(stmts):
            unit = st.unit(s, e)
            if not unit:
                continue
            mentions = mentions or _Mentions(st, stmts)
            v, lhs, op, kind, decl = unit
            # its scan: group[gi:] are the saves wired to it, vs from position vi on its names (gi = vi = 0 unless the
            # scan of an earlier save was also its own, see _persist_scan)
            last_mut, stop, later_mut, group, gi, vs, vi = known[k] if k in known else \
                _persist_scan(mask, st, stmts, mentions, k, unit, known)
            if stop and last_mut is None and not later_mut:
                call = re.match(r"^(?:[\w$.]+ ?\. ?)?([\w$]+) ?\(", st.facts(*stmts[stop[0]])[1])
                passed = re.match(r"([\w$]+) passed on", stop[1])
                if call and passed and vs.get(passed.group(1), -1) >= vi and not re.match(
                        r"(?:log|debug|info|warn|error|trace|println|print|printf|format|assert\w*|requireNonNull|add|put|"
                        r"contains|remove|equals|hash\w*|validate\w*|check\w*)$", call.group(1)):
                    found.append(("report", s, e, v, op, f"{v} is passed to {call.group(1)}() right after {op}() - if that "
                                  f"fills {v}, Hibernate writes it unfilled", None, None))
                continue
            if last_mut is None and not later_mut:
                continue
            if lhs and decl and lhs != v and last_mut is not None and any(
                    _uses(st.facts(*stmts[j])[0], lhs) for j in range(k + 1, last_mut + 1)):
                found.append(("report", s, e, v, op, f"the result of {op}() ({lhs}) is used while {v} is still being filled", None, None))
                continue
            if last_mut is not None:
                group = [g for g in group[gi:] if g[1] <= stmts[last_mut][1]]
                found.append(("fix", s, e, v, op, kind, stmts[last_mut][1], group))
                if first_fix_only:
                    break
            if later_mut and stop:
                found.append(("report", s, e, v, op, f"{v} is filled further after: {stop[1]}", None, None))
    return found


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _move_statements(text: str, spans: list[tuple[int, int]], after: int) -> str:
    """Move the statements text[s:e] (in their order) behind the statement that ends at 'after' (a later position), each on
    a line of its own with the indentation of the first one's line; a // comment after 'after' stays on its line."""
    line_start = text.rfind("\n", 0, spans[0][0]) + 1
    indent = re.match(r"[ \t]*", text[line_start:]).group(0)
    after_nl = text.find("\n", after)
    after_nl = len(text) if after_nl < 0 else after_nl
    rest = text[after:after_nl].strip()
    at = after_nl if (not rest or rest.startswith("//")) else after
    mark = "\0spring-migrate-move\0"
    text = text[:at] + mark + text[at:]
    moved = []
    for s, e in reversed(spans):
        ls = text.rfind("\n", 0, s) + 1
        nl = text.find("\n", e)
        nl = len(text) if nl < 0 else nl
        moved.insert(0, text[s:e])
        if not text[ls:s].strip() and not text[e:nl].strip():
            text = text[:ls] + text[nl + 1:]
        else:
            ce = e
            while ce < len(text) and text[ce] in " \t":
                ce += 1
            text = text[:s] + text[ce:]
    return text.replace(mark, "".join("\n" + indent + st for st in moved))


def _move_statement(text: str, s: int, e: int, after: int) -> str:
    return _move_statements(text, [(s, e)], after)


def fix_early_persists(root: Path, apply: bool = True) -> tuple[list[str], list[str]]:
    """Move persist()/save*() behind the code that fills the entity, where nothing in between needs it persisted; report
    the others. Also reports factory methods that persist and return an entity their callers fill afterwards.
    apply=False: change nothing, report every early persist (also the movable ones)."""
    changes, todo = [], []
    factories: dict[str, str] = {}
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"\.\s*(?:" + "|".join(_PERSIST_OPS) + r")\s*\(", t):
            continue
        moved = 0
        for _ in range(50 if apply else 0):                    # positions change with each round
            fixes = [f for f in analyze_early_persists(t, first_fix_only=True) if f[0] == "fix"]
            if not fixes:
                break
            # The first move of each block, in the order one move per round would make them: a block's next move depends
            # on its earlier ones, not on moves in other blocks (a compound statement is a barrier, a change or a read
            # whatever the order inside it). Moves whose lines overlap wait for the next round.
            mask = java_code_mask(t)
            closes = _bracket_closes(mask, "{}")
            opens = [m.start() for m in re.finditer(r"\{", mask)]
            taken: list[tuple[int, int, tuple]] = []
            blocks: set[int] = set()
            for f in fixes:
                k = bisect.bisect_left(opens, f[1]) - 1
                while k >= 0 and closes.get(opens[k], len(mask)) < f[1]:
                    k -= 1
                block = opens[k] if k >= 0 else -1
                if block in blocks:
                    continue
                blocks.add(block)
                lo = t.rfind("\n", 0, f[7][0][0]) + 1              # the lines the move rewrites
                hi = t.find("\n", f[6])
                hi = len(t) if hi < 0 else hi + 1
                if all(hi <= a or lo >= b for a, b, _ in taken):
                    taken.append((lo, hi, f))
            done, t2, shifts = 0, t, []
            for lo, hi, (_, s, e, v, op, kind, after, group) in taken:
                d = sum(dl for h, dl in shifts if h <= lo)       # moves made before it in the text
                t3 = _move_statements(t2, [(a + d, b + d) for a, b in group], after + d)
                if t3 == t2:
                    continue
                changes.append(f"{rel(p, root)}:{_line_of(t2, s + d)}: {op}({v}) moved behind the code that fills {v} (Hibernate "
                               f"inserts the state at {op}(), OpenJPA the state at flush)")
                shifts.append((hi, len(t3) - len(t2)))
                t2, done = t3, done + 1
            if not done:
                break
            t, moved = t2, moved + done
        if moved:
            write_file(p, t)
        mask = java_code_mask(t)
        for kind_, s, e, v, op, detail, _, _ in analyze_early_persists(t, mask):
            if kind_ == "fix":                         # apply: one that could not be moved
                todo.append(f"{rel(p, root)}:{_line_of(t, s)}: early {op}({v}) - {v} is filled afterwards")
            elif kind_ == "report":
                todo.append(f"{rel(p, root)}:{_line_of(t, s)}: early {op}({v}) - {detail}. Hibernate writes the state of "
                            f"{op}(): fill {v} before {op}() (or set the values it needs first)")
        for m in re.finditer(r"\b([\w$]+)\s*\([^;{)]*\)\s*(?:throws\s+[\w.]+(?:\s*,\s*[\w.]+)*\s*)?\{", mask):
            name = m.group(1)
            if name in ("if", "for", "while", "switch", "catch", "synchronized"):
                continue
            b0 = m.end() - 1
            body = mask[b0:_match_close(mask, b0)]
            returned = None                           # name -> where it is returned last
            for pm in re.finditer(r"(?:^|[;{}]\s*)(?:(?:final\s+)?[\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*\s+)?([\w$]+\s*=\s*)?"
                                  r"[\w$.()]+\s*\.\s*(?:persist|save|saveAndFlush)\s*\(\s*([\w$]+)\s*\)\s*;", body):
                if returned is None:                  # one pass, not a search of the rest of the method per save
                    returned = {rm.group(1): rm.start() for rm in re.finditer(r"\breturn\s+([\w$]+)\s*;", body)}
                if returned.get(pm.group(2), -1) >= pm.end():
                    factories[name] = f"{rel(p, root)}:{_line_of(t, b0 + pm.start())}"
    if factories:
        rx = re.compile(r"(?:[\w.<>?\[\], ]+\s+)?([\w$]+)\s*=\s*(?:[\w$.()]+\s*\.\s*)?(" + "|".join(map(re.escape, factories)) + r")\s*\(")
        for p in java_sources(root):
            t = read(p) or ""
            if factories.keys().isdisjoint(re.findall(r"[\w$]+", t)):
                continue
            mask = java_code_mask(t)
            st, closes = _Statements(mask), _bracket_closes(mask, "{}")
            for bm in re.finditer(r"\{", mask):
                b0 = bm.start()
                stmts = st.block(b0 + 1, closes.get(b0, len(mask) - 1))
                for k, (s, e) in enumerate(stmts):
                    m = rx.match(st.facts(s, e)[1])
                    if not m:
                        continue
                    w = m.group(1)
                    for (x, y) in stmts[k + 1:]:
                        if _classify(mask, x, y, {w: 0}, False, st)[0] == "mutation":
                            todo.append(f"{rel(p, root)}:{_line_of(t, x)}: {w} comes from {m.group(2)}() which already persisted "
                                        f"it ({factories[m.group(2)]}) and is filled afterwards - Hibernate writes the state of "
                                        f"persist(): fill it before {m.group(2)}() persists it, or persist it here after filling")
                            break
    return changes, todo


def java_string_literals(text: str) -> list[str]:
    out = []
    for m in _LITERAL_RX.finditer(text):
        lit = m.group(0)
        if lit.startswith('"""'):
            out.append(lit[3:-3])
        elif lit.startswith('"'):
            out.append(lit[1:-1])
    return out


def fix_bulk_update_entities(root: Path) -> tuple[list[str], list[str]]:
    """@DynamicUpdate on the entities that JPQL or native bulk UPDATEs change. Hibernate writes every column of a changed
    entity, so a loaded entity would overwrite a column a bulk update changed in the meantime; OpenJPA wrote only the changed
    columns. The annotation makes Hibernate do the same - for exactly these entities, instead of a global setting."""
    changes, todo = [], []
    entities: dict[str, Path] = {}           # class simple name / entity name / table name (upper) -> file
    tables: dict[str, Path] = {}
    parents: dict[str, str] = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?Entity\b", t):
            continue
        cm = re.search(r"\bclass\s+(\w+)(?:<[^>]*>)?(?:\s+extends\s+([\w.]+))?", t)
        if not cm:
            continue
        entities[cm.group(1)] = p
        if cm.group(2):
            parents[cm.group(1)] = cm.group(2).rsplit(".", 1)[-1]
        en = re.search(r"@(?:[\w.]+\.)?Entity\s*\(\s*(?:name\s*=\s*)?\"(\w+)\"", t)
        if en:
            entities[en.group(1)] = p
        tb = re.search(r"@(?:[\w.]+\.)?Table\s*\([^)]*?name\s*=\s*\"([\w.]+)\"", t)
        tables[(tb.group(1) if tb else cm.group(1)).rsplit(".", 1)[-1].upper()] = p
    if not entities:
        return changes, todo
    hit: dict[Path, set[str]] = {}
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"update", t, re.I):
            continue
        for lit in java_string_literals(t):
            for m in re.finditer(r"\bupdate\s+([\w.]+)(?:\s+(?:as\s+)?\w+)?\s+set\b", lit, re.I):
                name = m.group(1).rsplit(".", 1)[-1]
                target = entities.get(name) or tables.get(name.upper())
                if target:
                    hit.setdefault(target, set()).add(rel(p, root))
    for target in list(hit):                   # subclasses share the table rows
        name = next((n for n, f in entities.items() if f == target), None)
        for child, parent in parents.items():
            if parent == name and entities.get(child):
                hit.setdefault(entities[child], set()).update(hit[target])
    for p, where in sorted(hit.items()):
        t = read(p) or ""
        if re.search(r"@(?:org\.hibernate\.annotations\.)?DynamicUpdate\b", t):
            continue
        new = re.sub(r"(^[ \t]*@(?:[\w.]+\.)?Entity\b)", "@DynamicUpdate\n\\1", t, count=1, flags=re.M)
        new = add_import(new, "org.hibernate.annotations.DynamicUpdate")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: @DynamicUpdate - bulk UPDATEs change this entity ({', '.join(sorted(where)[:3])}); "
                           f"Hibernate would overwrite their columns with the loaded values, OpenJPA wrote only changed columns")
    return changes, todo


# --------------------------------------------------------------------------- #
# save()/saveAndFlush()/merge() of an entity that is already managed: redundant in JPA (the change is flushed anyway),
# but Hibernate copies the entity onto itself and rebuilds its collections - a loop over one of them then fails with a
# ConcurrentModificationException, new children can be inserted twice. OpenJPA only cascaded. The Hibernate way is not
# to call it: removed where the entity is provably managed. merge() of a new entity becomes persist().
# --------------------------------------------------------------------------- #
_LOAD_EXPR = re.compile(r"\.\s*(?:findById\s*\(.*\)\s*\.\s*(?:get|orElseThrow|orElseGet|orElse)|getById|getReferenceById|getOne"
                        r"|getReference|find|load\w*|find\w*By\w*|get\w*By\w*|getSingleResult|merge)\s*\(")
# Method and constructor headers. The annotations (arguments of any nesting) and modifiers before a member are skipped
# by a scanner; _HEAD_RX matches the rest - type parameters, the type (one name with generics and array brackets, no
# blanks outside <...>; none for a constructor), the name, parameters and throws up to the `{` - and is only tried
# where a member can start. The earlier single expression, tried at every position with a type that could contain
# blanks, took minutes on one long string literal (blanked to spaces in the mask) and more with every comment line.
_GENERIC = r"<(?:[^<>;{}()]|<(?:[^<>;{}()]|<[^<>;{}()]*>)*>)*>"
_HEAD_RX = re.compile(rf"(?:{_GENERIC}\s*)?(?:[\w$.]+(?:\s*{_GENERIC})?(?:\s*\[\s*\])*\s+)?"
                      r"(?P<name>\w+)\s*\((?P<params>[^;{}]*)\)\s*(?:throws\s+[\w.,\s]+)?\{")
_MEMBER_START_RX = re.compile(r"\A|[;{}]")
_ANNOTATION_RX = re.compile(r"@(?!interface\b)[\w.]+\s*")
_MODIFIER_RX = re.compile(r"(?:public|protected|private|static|final|synchronized|abstract|default|strictfp|transient|volatile"
                          r"|native)\s+")
# The rest of a field declaration behind its annotations and modifiers: type, name, initializer.
_FIELD_TAIL_RX = re.compile(r"[\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*\s+(\w+)\s*(?:=[^;]*)?;")
_WS_RX = re.compile(r"\s*")
_CLASS_KEYWORD_RX = re.compile(r"class\s+\w")


def _bracket_closes(mask: str, pair: str = "()") -> dict[int, int]:
    """{index of each opening bracket: index of its closing one} for one kind of bracket in a masked source - what
    _match_close finds, for all of them in one pass. Brackets that are never closed are left out."""
    out, stack = {}, []
    for m in re.finditer(f"[{re.escape(pair)}]", mask):
        if m.group() == pair[0]:
            stack.append(m.start())
        elif stack:
            out[stack.pop()] = m.start()
    return out


def _member_prefixes(mask: str):
    """(i, j) for each place in a masked source where a declaration can start - the beginning and after `;`, `{`, `}` -
    with mask[i:j] its annotations and modifiers. Linear in the size of the source."""
    closes = None
    for b in _MEMBER_START_RX.finditer(mask):
        i = j = _WS_RX.match(mask, b.end()).end()
        while True:
            a = _ANNOTATION_RX.match(mask, j)
            if a:
                j = a.end()
                if mask.startswith("(", j):
                    closes = closes if closes is not None else _bracket_closes(mask)
                    j = _WS_RX.match(mask, closes.get(j, len(mask) - 1) + 1).end()
                continue
            a = _MODIFIER_RX.match(mask, j)
            if not a:
                break
            j = a.end()
        yield i, j


class _MethodHead:
    """A method header for analyze_redundant_merges: group('pre') - its annotations and modifiers -, group('name'),
    group('params') and end(), the index behind its `{`."""
    __slots__ = ("pre", "m")

    def __init__(self, pre: str, m):
        self.pre, self.m = pre, m

    def group(self, name: str) -> str:
        return self.pre if name == "pre" else self.m.group(name)

    def end(self) -> int:
        return self.m.end()


def _method_heads(mask: str):
    """The method and constructor headers of a masked source, outer before inner ones; linear in its size."""
    done = 0
    for i, j in _member_prefixes(mask):
        if i < done:
            continue
        m = _HEAD_RX.match(mask, j)
        if m:
            done = m.end()
            yield _MethodHead(mask[i:j], m)


_SAVE_STMT = re.compile(r"(?:(?P<decl>[A-Z][\w.<>]*\s+)?(?P<lhs>[\w$]+)\s*=\s*|(?P<ret>return\s+))?(?P<recv>(?:this\s*\.\s*)?[\w$]+"
                        r"(?:\s*\(\s*\))?)\s*\.\s*(?P<op>save|saveAndFlush|merge)\s*\(\s*(?P<var>[\w$]+)\s*\)\s*;")


def _tx_ok(annotations: str) -> bool | None:
    """True/False when the annotations say (not) transactional, None when they say nothing."""
    m = re.search(r"@(?:[\w.]+\.)?(?:Transactional|DataJpaTest)\b(\s*\((?:[^()]|\([^()]*\))*\))?", annotations)
    if not m:
        return None
    args = m.group(1) or ""
    return not re.search(r"readOnly\s*=\s*true|Propagation\.(?:NEVER|NOT_SUPPORTED|SUPPORTS)", args)


def _entity_mappings(root: Path):
    files, parents, entities = {}, {}, set()
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass)\b", t):
            continue
        cm = re.search(r"\bclass\s+(\w+)(?:<[^>]*>)?(?:\s+extends\s+([\w.]+))?", t)
        if cm:
            files[cm.group(1)] = p
            parents[cm.group(1)] = cm.group(2).rsplit(".", 1)[-1] if cm.group(2) else None
            if re.search(r"@(?:[\w.]+\.)?Entity\b", t):
                entities.add(cm.group(1))
    return files, parents, entities


def _merge_only_cascade(name: str, files: dict, parents: dict) -> bool:
    """A relationship cascades MERGE but not PERSIST: without the save() its new children would not be written."""
    seen = set()
    while name and name in files and name not in seen:
        seen.add(name)
        code = java_code_mask(read(files[name]) or "")
        for m in re.finditer(r"cascade\s*=\s*(\{[^}]*\}|[\w.]+)", code):
            if "MERGE" in m.group(1) and not re.search(r"\b(?:PERSIST|ALL)\b", m.group(1)):
                return True
        name = parents.get(name)
    return False


def analyze_redundant_merges(text: str, entities: set, files: dict, parents: dict, root: Path | None = None):
    """[('remove'|'flush'|'alias'|'return'|'persist'|'risk', start, end, var, op, replacement_or_reason)] for one file."""
    mask = java_code_mask(text)
    out = []
    class_tx = None
    for i, j in _member_prefixes(mask):
        if j > i and _CLASS_KEYWORD_RX.match(mask, j):
            class_tx = class_tx or _tx_ok(mask[i:j])
    braces = _bracket_closes(mask, "{}")
    for mm in _method_heads(mask):
        if mm.group("name") in ("if", "for", "while", "switch", "catch", "synchronized", "return", "new", "try"):
            continue
        b0 = mm.end() - 1
        if b0 not in braces:
            continue                                 # never closed: the file does not compile here - leave it alone
        b1 = braces[b0]
        body = mask[b0:b1]
        tx = _tx_ok(mm.group("pre"))
        tx = class_tx if tx is None else tx
        managed: dict[str, int] = {}
        fresh: dict[str, int] = {}
        loops = []
        for d in re.finditer(r"(?<![\w.$])(?P<type>[A-Z]\w*)\s+(?P<var>[\w$]+)\s*=\s*(?P<expr>[^;]+);", body):
            if d.group("type") in entities and re.match(r"new\s", d.group("expr").strip()):
                fresh[d.group("var")] = d.start()
            elif d.group("type") in entities and _LOAD_EXPR.search(d.group("expr")) and "new " not in d.group("expr"):
                managed[d.group("var")] = d.start()
        for f in re.finditer(r"\bfor\s*\(\s*(?:final\s+)?(?P<type>[A-Z][\w.<>]*)\s+(?P<var>[\w$]+)\s*:", body):
            head_end = _match_close(body, body.index("(", f.start()))
            it = body[f.end():head_end]
            after = _statement_end(body, head_end + 1, len(body)) if head_end + 1 < len(body) else len(body)
            loops.append((f.start(), after, it))
            if f.group("type") in entities and (_LOAD_EXPR.search(it) or re.search(r"getResultList|findAll", it) or any(
                    re.search(rf"\b{re.escape(v)}\s*\.\s*get\w+\s*\(", it) for v in managed)):
                managed[f.group("var")] = f.start()
        for v in list(managed) + list(fresh):
            for a in re.finditer(rf"(?<![\w.$]){re.escape(v)}\s*=[^=]", body):
                stmt_start = max(body.rfind(";", 0, a.start()), body.rfind("{", 0, a.start()), body.rfind("}", 0, a.start()))
                stmt = body[stmt_start + 1: body.find(";", a.start()) + 1]
                if (managed.get(v, fresh.get(v)) or 0) >= a.start() - len(v) - 40 and re.search(r"[A-Z]\w*\s+" + re.escape(v) + r"\s*=", stmt):
                    continue                         # the declaration itself
                if re.search(rf"^\s*{re.escape(v)}\s*=\s*[\w$.()]+\s*\.\s*(?:save|saveAndFlush|merge)\s*\(\s*{re.escape(v)}\s*\)\s*;", stmt):
                    continue
                managed.pop(v, None)
                fresh.pop(v, None)
        decls: dict[str, str] | None = None
        for sm_ in _SAVE_STMT.finditer(body):
            k = sm_.start() - 1                      # a statement of its own: nothing but blanks back to ; { or }
            while k >= 0 and body[k].isspace():
                k -= 1
            if k >= 0 and body[k] not in ";{}":
                continue
            v, op, recv = sm_.group("var"), sm_.group("op"), sm_.group("recv")
            if op == "merge" and not re.search(r"em\b|entityManager|session", recv, re.I) and not _repo_receiver(mask, recv):
                continue
            if op != "merge" and not _repo_receiver(mask, recv):
                continue
            s, e = b0 + sm_.start(), b0 + sm_.end()
            if decls is None:                        # the first declaration of each name, in one pass (not one per save)
                decls = {}
                for d in re.finditer(r"(?<![\w.$])([A-Z]\w*)\s+([\w$]+)\s*[=:;,)]", mm.group("params") + ")" + body):
                    decls.setdefault(d.group(2), d.group(1))
            decl_t = decls.get(v)
            if v in managed and managed[v] < sm_.start() and tx and decl_t in entities and not _merge_only_cascade(decl_t, files, parents):
                if sm_.group("ret"):
                    out.append(("return", s, e, v, op, f"return {v};"))
                elif sm_.group("decl") and sm_.group("lhs") != v:
                    out.append(("alias", s, e, v, op, f"{sm_.group('decl').strip()} {sm_.group('lhs')} = {v};"))
                elif sm_.group("lhs") and sm_.group("lhs") != v:
                    out.append(("alias", s, e, v, op, f"{sm_.group('lhs')} = {v};"))
                elif op == "saveAndFlush":
                    out.append(("flush", s, e, v, op, f"{recv.strip()}.flush();"))
                else:
                    out.append(("remove", s, e, v, op, ""))
                continue
            if op == "merge" and v in fresh and fresh[v] < sm_.start() and not sm_.group("lhs") and not sm_.group("ret") \
                    and not re.search(rf"\.\s*(?:persist|save\w*|merge)\s*\(\s*{re.escape(v)}\s*\)", body[fresh[v]:sm_.start()]):
                out.append(("persist", s, e, v, op, f"{recv.strip()}.persist({v});"))
                continue
            if v in fresh:
                continue
            for (l0, l1, it) in loops:
                if l0 < sm_.start() < l1 and re.search(r"\.\s*get\w+\s*\(\s*\)", it):
                    out.append(("risk", s, e, v, op, f"{op}({v}) inside a loop over {_norm(it)[:50]} - if {v} is already loaded, "
                                f"Hibernate rebuilds its collections and the loop can fail (ConcurrentModificationException); "
                                f"a loaded entity needs no {op}()"))
                    break
            else:
                if op == "merge" and re.search(rf"\b{re.escape(v)}\s*\.\s*(?:get\w+\s*\(\s*\)\s*\.\s*add|add\w+)\s*\(", body[:sm_.start()]):
                    out.append(("risk", s, e, v, op, f"merge({v}) after adding to its collections - if {v} is already loaded, "
                                f"the new elements can be inserted twice; a loaded entity needs no merge()"))
    return out


def fix_redundant_merges(root: Path, apply: bool = True) -> tuple[list[str], list[str]]:
    """Remove save()/saveAndFlush()/merge() of entities that are provably managed (loaded in the same transactional method,
    no MERGE-only cascade); merge() of a new entity -> persist(); report the risky rest. apply=False: report only."""
    changes, todo = [], []
    files, parents, entities = _entity_mappings(root)
    if not entities:
        return changes, todo
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"\.\s*(?:save|saveAndFlush|merge)\s*\(", t):
            continue
        found = analyze_redundant_merges(t, entities, files, parents)
        new = t
        for kind, s, e, v, op, repl in sorted(found, key=lambda f: -f[1]):
            where = f"{rel(p, root)}:{_line_of(t, s)}"
            if kind == "risk":
                todo.append(f"{where}: {repl}")
                continue
            if not apply:
                todo.append(f"{where}: {op}({v}) of a {'new' if kind == 'persist' else 'loaded'} entity")
                continue
            ls = new.rfind("\n", 0, s) + 1
            nl = new.find("\n", e)
            nl = len(new) if nl < 0 else nl
            if kind == "remove" and not new[ls:s].strip() and not new[e:nl].strip():
                new = new[:ls] + new[nl + 1:]
            else:
                new = new[:s] + repl + new[e:]
            changes.append(f"{where}: " + {
                "remove": f"{op}({v}) removed - {v} is loaded in this transaction, its changes are written at flush "
                          f"(Hibernate's merge() would rebuild its collections)",
                "flush": f"saveAndFlush({v}) -> flush() - {v} is loaded in this transaction",
                "alias": f"{op}({v}) of a loaded entity replaced by {v} itself",
                "return": f"{op}({v}) of a loaded entity replaced by {v} itself",
                "persist": f"merge({v}) of a new entity -> persist({v}) (merge() would insert a copy)"}[kind])
        if apply and new != t:
            write_file(p, new)
    return changes, todo


# --------------------------------------------------------------------------- #
# Further code that only worked because of OpenJPA - rewritten the Hibernate way
# --------------------------------------------------------------------------- #
def _entity_classes(root: Path) -> dict[str, tuple[Path, str]]:
    """class simple name -> (file, text) for @Entity / @MappedSuperclass / @Embeddable classes."""
    out = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass)\b", t):
            cm = re.search(r"\bclass\s+(\w+)", java_code_mask(t))
            if cm:
                out[cm.group(1)] = (p, t)
    return out


def fix_entity_proxy_safety(root: Path) -> tuple[list[str], list[str]]:
    """getClass() of a Hibernate proxy is the proxy class (OpenJPA had no proxies): a hand-written equals() comparing
    getClass() is false between an entity and its proxy - Hibernate.getClass() gives the entity class for both.
    final entity classes/methods are reported: Hibernate creates no proxy for them and loads such references at once
    (verified on 5.6) - removing final would enable lazy proxies, a behaviour change to decide on purpose."""
    changes, todo = [], []
    for name, (p, t) in _entity_classes(root).items():
        mask = java_code_mask(t)
        new = t
        edits = []
        cm = re.search(r"\b((?:public|protected|abstract)\s+)*final\s+(?=(?:(?:public|protected|abstract)\s+)*class\s+" + re.escape(name) + r"\b)", mask)
        if cm:
            f = re.search(r"\bfinal\s+", mask[cm.start():cm.end()])
            edits.append((cm.start() + f.start(), cm.start() + f.end(), ""))
        for mm in re.finditer(r"(?m)^[ \t]*((?:(?:public|protected)\s+)(?:(?:synchronized|static)\s+)*)final\s+(?!static\b)"
                              r"(?=(?:(?:synchronized|static|native|strictfp)\s+)*(?:<[^;{}()]*>\s*)?[\w$.]+(?:\s*<[^;{}()=]*>)?"
                              r"(?:\s*\[\s*\])*\s+\w+\s*\()", mask):
            if "static" in mm.group(1):
                continue
            f = re.search(r"\bfinal\s+", mask[mm.start():mm.end()])
            edits.append((mm.start() + f.start(), mm.start() + f.end(), ""))
        if edits:
            todo.append(f"{rel(p, root)}: {name} has final methods or is final - Hibernate creates no proxies for it and loads "
                        f"references to it at once (no lazy loading); removing final enables proxies (then getClass()/instanceof "
                        f"see the proxy class)")
        edits = []
        n_final = 0
        for em_ in re.finditer(r"\bpublic\s+boolean\s+equals\s*\(\s*(?:final\s+)?Object\s+(\w+)\s*\)\s*\{", mask):
            o = em_.group(1)
            b0 = em_.end() - 1
            b1 = _match_close(mask, b0)
            seg = mask[b0:b1]
            for gm in re.finditer(r"(?<![\w$.])(?:this\s*\.\s*)?getClass\s*\(\s*\)", seg):
                edits.append((b0 + gm.start(), b0 + gm.end(), "Hibernate.getClass(this)"))
            for gm in re.finditer(rf"(?<![\w$.]){re.escape(o)}\s*\.\s*getClass\s*\(\s*\)", seg):
                edits.append((b0 + gm.start(), b0 + gm.end(), f"Hibernate.getClass({o})"))
        if not edits:
            continue
        for s, e, r in sorted(edits, reverse=True):
            new = new[:s] + r + new[e:]
        if "Hibernate.getClass(" in new and "Hibernate.getClass(" not in t:
            new = add_import(new, "org.hibernate.Hibernate")
        if write_if_changed(p, t, new):
            if n_final:
                changes.append(f"{rel(p, root)}: final removed ({n_final}x) - Hibernate proxies subclass the entity; a final "
                               f"getter is not intercepted and returns the proxy's empty field (e.g. getId() == null)")
            if len(edits) > n_final:
                changes.append(f"{rel(p, root)}: equals(): getClass() -> Hibernate.getClass(..) - a proxy's getClass() is the "
                               f"proxy class, so an entity was not equal to its own proxy")
    return changes, todo


def _id_types(root: Path) -> dict[str, str]:
    """entity class -> type of its @Id field (following superclasses)."""
    fields, parents = {}, {}
    for name, (p, t) in _entity_classes(root).items():
        mask = java_code_mask(t)
        idm = re.search(r"@(?:[\w.]+\.)?Id\b(?:\s*@[\w.]+(?:\s*\([^)]*\))?)*\s*(?:(?:private|protected|public)\s+)?([\w.]+)\s+\w+\s*[;=]", mask)
        if idm:
            fields[name] = idm.group(1).rsplit(".", 1)[-1]
        ext = re.search(rf"\bclass\s+{re.escape(name)}(?:<[^>]*>)?\s+extends\s+([\w.]+)", mask)
        if ext:
            parents[name] = ext.group(1).rsplit(".", 1)[-1]
    out = {}
    for name in set(fields) | set(parents):
        n, seen = name, set()
        while n and n not in fields and n not in seen:
            seen.add(n)
            n = parents.get(n)
        if n in fields:
            out[name] = fields[n]
    return out


def fix_id_literal_types(root: Path) -> tuple[list[str], list[str]]:
    """em.find(X.class, 10000L) for an entity whose id is Short/Integer: OpenJPA converted, Hibernate throws
    TypeMismatchException ('Provided id of the wrong type'). The literal gets the id's type."""
    changes, todo = [], []
    ids = _id_types(root)
    small = {k: v for k, v in ids.items() if v in ("Short", "short", "Integer", "int", "Byte", "byte")}
    if not small:
        return changes, todo
    rx = re.compile(r"(\.\s*(?:find|getReference|get|load|byId)\s*\(\s*(\w+)\.class\s*,\s*)(-?\d+)[lL](\s*[,)])")
    getters = _getter_types(root)
    for p in java_sources(root):
        t = read(p) or ""
        if ".class" not in t:
            continue
        n = 0

        def sub(m):
            nonlocal n
            typ = small.get(m.group(2))
            if not typ:
                return m.group(0)
            n += 1
            lit = m.group(3)
            if typ.lower() in ("short", "byte"):
                return f"{m.group(1)}({typ.lower()}) {lit}{m.group(4)}"
            return f"{m.group(1)}{lit}{m.group(4)}"
        new = rx.sub(sub, t)
        # a Long variable / Long getter as the id: convert it to the id's type (Long -> x.shortValue(), long -> (short) x)
        out, pos, nv = [], 0, 0
        for m in re.finditer(r"(\.\s*(?:find|getReference)\s*\(\s*(\w+)\.class\s*,\s*)([\w$]+(?:\s*\.\s*[\w$]+\s*\(\s*\))?)(\s*\))", new):
            typ = small.get(m.group(2))
            if not typ:
                continue
            arg = m.group(3)
            prim = {"short": "short", "byte": "byte", "integer": "int", "int": "int"}[typ.lower()]
            if "(" in arg:
                kind = getters.get(re.sub(r".*\.\s*", "", arg).split("(")[0].strip())
            else:
                before = java_code_mask(new)[:m.start()]
                stmt = before[max(before.rfind(";"), before.rfind("{")) + 1:]
                if re.search(rf"(?<![\w$]){re.escape(arg)}\s*(?:\)\s*)?->|\(\s*(?:[\w$]+(?:\s+|\s*,\s*))*{re.escape(arg)}\s*[,)]\s*->",
                             stmt):
                    continue                              # a lambda parameter: its type is not declared here
                kind = _declared_type(before, arg)
            if kind == "Long":
                rep = f"{arg}.{prim}Value()"
            elif kind == "long":
                rep = f"({prim}) {arg}"
            else:
                continue
            out.append(new[pos:m.start(3)] + rep)
            pos = m.end(3)
            nv += 1
        new = "".join(out) + new[pos:]
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {n + nv} lookup(s) with a long id for a Short/Integer id -> the id's type "
                           f"(Hibernate 5: 'Provided id of the wrong type', OpenJPA converted)")
    return changes, todo


def _declared_type(code_before: str, var: str) -> str | None:
    """Type of the nearest declaration of var before a position (local, parameter or field), e.g. 'Long'."""
    last = None
    for m in re.finditer(r"(?<![\w.])((?:java\.lang\.)?[A-Za-z_][\w.]*(?:<[^<>;]*>)?(?:\[\])?)\s+" + re.escape(var) + r"\s*(?=[=;,):])",
                         code_before):
        if m.group(1) not in ("return", "new", "throw", "case", "else", "yield", "assert", "instanceof"):
            last = m.group(1).replace("java.lang.", "")
    return last


def _getter_types(root: Path) -> dict[str, str]:
    """getter name -> return type, for names whose every declaration in the project (explicit or Lombok) agrees."""
    seen: dict[str, set] = {}
    for p in java_sources(root):
        t = java_code_mask(read(p) or "")
        for m in re.finditer(r"(?:public|protected)\s+(?:static\s+)?(?:final\s+)?([\w.]+)\s+(get\w+)\s*\(\s*\)", t):
            seen.setdefault(m.group(2), set()).add(m.group(1).replace("java.lang.", ""))
        if re.search(r"@(?:lombok\.)?(?:Data|Value|Getter)\b", t):
            for m in re.finditer(r"(?:private|protected)\s+(?:final\s+)?([\w.]+)\s+(\w+)\s*[;=]", t):
                seen.setdefault("get" + m.group(2)[0].upper() + m.group(2)[1:], set()).add(m.group(1).replace("java.lang.", ""))
    return {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}


def fix_positional_collection_order(root: Path) -> tuple[list[str], list[str]]:
    """getXs().get(0) on a List association without @OrderBy / @OrderColumn: the database returns the rows in no defined
    order - OpenJPA's SQL happened to return them in key order, Hibernate's differs. @OrderBy (by primary key) makes the
    order the code relies on explicit."""
    changes, todo = [], []
    ents = _entity_classes(root)
    used: dict[str, list[str]] = {}
    for p in java_sources(root):
        t = read(p) or ""
        for m in re.finditer(r"\.\s*get(\w+)\s*\(\s*\)\s*\.\s*(?:get\s*\(\s*[\w$]+\s*\)|getFirst\s*\(\s*\)|getLast\s*\(\s*\)|subList\s*\()",
                             java_code_mask(t)):
            used.setdefault(m.group(1)[0].lower() + m.group(1)[1:], []).append(f"{rel(p, root)}:{_line_of(t, m.start())}")
    for name, (p, t) in ents.items():
        mask = java_code_mask(t)
        new, n = t, 0
        for fm in reversed(list(re.finditer(r"((?:@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*)+)(?:(?:private|protected|public)\s+)?"
                                           r"(?:final\s+)?(List|Collection)\s*<\s*[\w.]+\s*>\s+(\w+)\s*[;=]", mask))):
            anns, field = fm.group(1), fm.group(3)
            if field not in used or not re.search(r"@(?:[\w.]+\.)?(?:OneToMany|ManyToMany|ElementCollection)\b", anns) \
                    or re.search(r"@(?:[\w.]+\.)?(?:OrderBy|OrderColumn)\b", anns):
                continue
            line_start = t.rfind("\n", 0, fm.start()) + 1
            indent = re.match(r"[ \t]*", t[line_start:]).group(0)
            rel_ann = re.search(r"@(?:[\w.]+\.)?(?:OneToMany|ManyToMany|ElementCollection)\b", anns)
            at = fm.start() + rel_ann.start()
            ann_line = t.rfind("\n", 0, at) + 1
            new = new[:ann_line] + f"{indent}@OrderBy\n" + new[ann_line:]
            n += 1
            todo.append(f"{rel(p, root)}: {name}.{field} gets @OrderBy (primary key order) - read by position at "
                        f"{', '.join(used[field][:3])}; without an order the database decides (OpenJPA and Hibernate differ). "
                        f"Use a business order instead if that is what the code means")
        if n:
            if "javax.persistence.*" not in new and "jakarta.persistence.*" not in new:
                ns = "jakarta" if "jakarta.persistence" in new else "javax"
                new = add_import(new, f"{ns}.persistence.OrderBy")
            write_file(p, new)
            changes.append(f"{rel(p, root)}: @OrderBy on {n} list association(s) read by position")
    return changes, todo




def _provider_literal(mask_expr: str) -> bool | None:
    """True/False when the masked expression is a JPA-provider check (isHibernate...(..), isOpenJpa...(..), negated or in
    parentheses), else None."""
    e, neg = mask_expr.strip(), False
    while e:
        if e.startswith("!"):
            neg, e = not neg, e[1:].strip()
        elif e.startswith("(") and _match_close(e, 0) == len(e) - 1:
            e = e[1:-1].strip()
        else:
            break
    m = re.match(r"(?:[\w$]+\s*\.\s*)*is(Hibernate|OpenJpa|OpenJPA)\w*\s*\(", e)
    if not m or _match_close(e, m.end() - 1) != len(e) - 1:
        return None
    return (m.group(1) == "Hibernate") != neg


def _split_top(mask: str, a: int, b: int, op: str) -> list[tuple[int, int]]:
    parts, depth, cur, i = [], 0, a, a
    while i < b:
        c = mask[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and mask.startswith(op, i):
            parts.append((cur, i))
            cur = i + len(op)
            i += len(op)
            continue
        i += 1
    parts.append((cur, b))
    return parts


def _simplify_provider_condition(text: str, mask: str, a: int, b: int):
    """Condition text[a:b] with provider checks replaced by their value (always Hibernate now) and simplified.
    -> None (no provider check), True/False (the whole condition is constant), or the simplified condition text."""
    groups, found = [], False
    for ga, gb in _split_top(mask, a, b, "||"):
        terms, val = [], True
        for ta, tb in _split_top(mask, ga, gb, "&&"):
            lit = _provider_literal(mask[ta:tb])
            if lit is None:
                terms.append(_norm(text[ta:tb]))
            else:
                found = True
                if not lit:
                    val = False
        if val is False:
            continue
        if not terms:
            return True if found else None
        groups.append(terms)
    if not found:
        return None
    if not groups:
        return False
    return " || ".join(" && ".join(t) if len(groups) == 1 or len(t) == 1 else "(" + " && ".join(t) + ")" for t in groups)


def _block_body(text: str, mask: str, s: int, e: int, indent: str) -> str:
    """Statements of the branch text[s:e] (a { block } or one statement), re-indented to indent."""
    if mask[s] == "{":
        body = text[s + 1:e - 1]
    else:
        body = text[s:e]
    lines = body.strip("\n").split("\n")
    common = min((len(l) - len(l.lstrip()) for l in lines[1:] if l.strip()), default=0) if mask[s] != "{" else \
        min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
    out = [lines[0].strip()] + [l[common:] for l in lines[1:]] if mask[s] != "{" else [l[common:] for l in lines]
    return "\n".join((indent + l) if l.strip() else "" for l in out).strip()


def _jumps(stmts: str) -> bool:
    """The statement list always leaves the block (its last statement is return/throw/break/continue)."""
    m = java_code_mask(stmts).rstrip()
    if not m.endswith(";"):
        return False
    depth, i = 0, len(m) - 2
    while i >= 0:
        c = m[i]
        if c in ")]}":
            depth += 1
        elif c in "([{":
            depth -= 1
        elif depth == 0 and c in ";{}":
            break
        i -= 1
    return re.match(r"\s*(?:return|throw|break|continue)\b", m[i + 1:]) is not None


def fix_provider_branches(root: Path) -> tuple[list[str], list[str]]:
    """JPA-provider checks (JpaUtil.isHibernateJpaProvider(em), isOpenJpa..(..)) are constant after the migration - the
    provider is always Hibernate: if/else (also single statements, else-if chains, conditions combined with && / ||) and
    ?: are reduced to the Hibernate branch; code that only the OpenJPA path reached (after a return in the kept branch)
    goes as well."""
    changes, todo = [], []
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"\bis(?:Hibernate|OpenJpa|OpenJPA)\w*\s*\(", t):
            continue
        new, n = t, 0
        for _ in range(100):
            mask = java_code_mask(new)
            hit = None
            for m in re.finditer(r"\bif\s*\(", mask):
                c0 = m.end() - 1
                c1 = _match_close(mask, c0)
                cond = _simplify_provider_condition(new, mask, c0 + 1, c1)
                if cond is None:
                    continue
                if isinstance(cond, str):
                    hit = (c0 + 1, c1, cond, False, "cond")
                    break
                b0 = _skip_ws(mask, c1 + 1, len(mask))
                then_end = _statement_end(mask, b0, len(mask))
                k = _skip_ws(mask, then_end, len(mask))
                els = None
                if _word_at(mask, k) == "else":
                    e0 = _skip_ws(mask, k + 4, len(mask))
                    els = (e0, _statement_end(mask, e0, len(mask)))
                end = els[1] if els else then_end
                line_start = new.rfind("\n", 0, m.start()) + 1
                indent = re.match(r"[ \t]*", new[line_start:]).group(0)
                keep = (b0, then_end) if cond else els
                repl = _block_body(new, mask, keep[0], keep[1], indent) if keep else ""
                hit = (m.start(), end, repl, bool(repl) and _jumps(repl), "if")
                break
            if not hit:
                # c ? a : b with a provider check as c
                for m in re.finditer(r"(?:[\w$]+\s*\.\s*)*is(?:Hibernate|OpenJpa|OpenJPA)\w*\s*\(", mask):
                    s0 = m.start()
                    while s0 > 0 and mask[s0 - 1] in "!( \t":
                        s0 -= 1
                    while mask[s0] in " \t":
                        s0 += 1
                    e0 = _match_close(mask, m.end() - 1) + 1
                    while True:
                        q = _skip_ws(mask, e0, len(mask))
                        if q < len(mask) and mask[q] == ")" and mask[s0:e0].count("(") > mask[s0:e0].count(")"):
                            e0 = q + 1
                            continue
                        break
                    q = _skip_ws(mask, e0, len(mask))
                    if q >= len(mask) or mask[q] != "?":
                        continue
                    lit = _provider_literal(mask[s0:e0])
                    if lit is None:
                        continue
                    depth, nest, colon, i = 0, 0, None, q + 1
                    while i < len(mask):
                        c = mask[i]
                        if c in "([{":
                            depth += 1
                        elif c in ")]}":
                            if depth == 0:
                                break
                            depth -= 1
                        elif depth == 0 and c == "?":
                            nest += 1
                        elif depth == 0 and c == ":":
                            if nest:
                                nest -= 1
                            elif colon is None:
                                colon = i
                            else:
                                break
                        elif depth == 0 and c in ";,":
                            break
                        i += 1
                    if colon is None:
                        continue
                    branch = new[q + 1:colon] if lit else new[colon + 1:i]
                    hit = (s0, i, branch.strip(), False, "ternary")
                    break
            if not hit:
                break
            s, e, r, jumps, kind = hit
            if kind == "if" and not r:
                ls = new.rfind("\n", 0, s) + 1
                nl = new.find("\n", e)
                new = new[:ls] + new[(nl + 1) if nl >= 0 else e:]
            else:
                new = new[:s] + r + new[e:]
                e = s + len(r)
            if jumps:
                # statements after the kept branch were only reachable on OpenJPA: drop them (up to the block's end / next case)
                mask = java_code_mask(new)
                depth, j = 0, e
                while j < len(mask):
                    if mask[j] in "([{":
                        depth += 1
                    elif mask[j] in ")]}":
                        if depth == 0:
                            break
                        depth -= 1
                    j += 1
                lab = re.search(r"(?m)^[ \t]*(?:case\b[^:\n]*|default\s*):", mask[e:j])
                if lab:
                    cut = e + lab.start()
                    if new[e:cut].strip():
                        new = new[:e] + "\n" + new[cut:]
                elif new[e:j].strip():
                    ls = new.rfind("\n", 0, j) + 1
                    new = new[:e] + ("\n" + new[ls:] if not new[ls:j].strip() else " " + new[j:])
            n += 1
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {n} JPA-provider check(s) reduced to the Hibernate path (the provider is always "
                           f"Hibernate now; the OpenJPA path was dead code)")
    return changes, todo




_OPENJPA_MESSAGES = (
    (r"selected no result, but expected unique result", "found for query", None),
    (r"selected \d+ results, but expected unique result", "did not return a unique result", None),
    (r"results?, but expected unique result", "did not return a unique result", None),
    (r"but expected unique result", "did not return a unique result",
     r"(?i)multiple|non.?unique|mehrere|zwei|two|dublett|duplicate"),
    (r"but expected unique result", "found for query", r"(?i)no.?result|keine?|none|empty|not.?found|nicht.?gefunden|leer"),
)


def fix_openjpa_message_assertions(root: Path) -> tuple[list[str], list[str]]:
    """Tests that compare OpenJPA's exception texts: the parts that Hibernate 5.6 and 6/7 share."""
    changes, todo = [], []
    for p in java_sources(root):
        if "/src/test/" not in p.as_posix():
            continue
        t = read(p) or ""
        if "expected unique result" not in t and "openjpa" not in t.lower():
            continue
        new, n = t, 0
        for m in reversed(list(re.finditer(r"\"((?:[^\"\\\n]|\\.)*expected unique result(?:[^\"\\\n]|\\.)*)\"", t))):
            lit = m.group(1)
            ctx_start = max(t.rfind("void ", 0, m.start()), 0)
            ctx = t[ctx_start:m.end() + 200]
            repl = None
            for rx, hib, need in _OPENJPA_MESSAGES:
                if re.search(rx, lit) and (need is None or re.search(need, ctx)):
                    repl = hib
                    break
            if repl is None:
                todo.append(f"{rel(p, root)}:{_line_of(t, m.start())}: test expects OpenJPA's message \"{lit[:60]}\" - Hibernate: "
                            f"\"did not return a unique result\" (several) / \"found for query\" (none); better assert the exception type")
                continue
            new = new[:m.start()] + f'"{repl}"' + new[m.end():]
            n += 1
        for m in re.finditer(r"\"[^\"\n]*\b(?:openjpa|OpenJPA)\b[^\"\n]*\"", new):
            todo.append(f"{rel(p, root)}:{_line_of(new, m.start())}: test refers to OpenJPA ({m.group(0)[:60]}) - check what it expects")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {n} expected OpenJPA exception text(s) -> the part Hibernate 5.6 and 6/7 share")
    return changes, todo


def report_treeset_sorting(root: Path) -> tuple[list[str], list[str]]:
    """new TreeSet<>(comparator) + addAll(list) as a sort: elements with the same sort key collapse into one - which one
    survives depends on the list order, and that order is not the same under Hibernate as under OpenJPA."""
    todo = []
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        mask = java_code_mask(t)
        for m in re.finditer(r"new\s+TreeSet\s*<[^>]*>\s*\(\s*([\w$.:()](?:[\w$.:()\s]*[\w$.:()])?)\s*\)\s*;", mask):
            body_end = mask.find("}", m.end())
            if re.search(r"\.\s*addAll\s*\(", mask[m.end():body_end]) and re.search(r"new\s+(?:ArrayList|LinkedList)\s*<", mask[m.end():body_end]):
                todo.append(f"{rel(p, root)}:{_line_of(t, m.start())}: a list is sorted through new TreeSet<>({_norm(m.group(1))[:40]}): "
                            f"elements with the same sort key are dropped, and which one stays depends on the list order "
                            f"(different under Hibernate than under OpenJPA) - sort with list.sort(..)/stream().sorted(..) "
                            f"unless dropping is intended")
    return [], todo


def fix_openjpa_leftover_config(root: Path) -> tuple[list[str], list[str]]:
    """Dead OpenJPA logging settings; a '|' missing before the line break in pipe-separated property maps."""
    changes, todo = [], []
    for f in walk(root):
        if f.suffix not in (".properties", ".yml", ".yaml", ".xml"):
            continue
        t = read(f) or ""
        new = t
        if f.suffix == ".properties":
            new = re.sub(r"(?m)^[ \t]*(?:logging\.level|log4j\.logger|log4j2?\.logger\.\w+\.name)\.?openjpa[\w.]*\s*[=:].*\n?", "", new)
            lines = new.split("\n")
            if sum(1 for l in lines if l.rstrip().endswith("|\\")) >= 2:
                for i, l in enumerate(lines[:-1]):
                    s = l.rstrip()
                    if s.endswith("\\") and not s.endswith("|\\") and not s.endswith("=\\") and "=" in s \
                            and re.match(r"\s*[\w.\-]+\s*=", lines[i + 1]) and not s.lstrip().startswith("#"):
                        lines[i] = s[:-1] + "|\\"
                new = "\n".join(lines)
        elif f.suffix in (".yml", ".yaml"):
            new = re.sub(r"(?m)^([ \t]+)openjpa(?:\.[\w.]+)?\s*:\s*\w+\s*\n", "", new) if re.search(r"(?m)^\s*level\s*:", new) else new
        elif f.name.startswith(("logback", "log4j")):
            new = re.sub(r"(?m)^[ \t]*<[lL]ogger\s+name=\"openjpa[\w.]*\"[^>]*/>\s*\n", "", new)
        if write_if_changed(f, t, new):
            changes.append(f"{rel(f, root)}: OpenJPA leftovers in the configuration fixed (logging for openjpa.* removed / "
                           f"missing '|' between map entries added)")
    return changes, todo


def _lazy_associations(root: Path) -> dict[str, dict[str, str]]:
    """entity -> {getter: 'many' | 'one'} for associations fetched lazily (collections by default, to-one with
    fetch = LAZY), following superclasses."""
    own, parents = {}, {}
    rel_rx = re.compile(r"@(?:[\w.]+\.)?(OneToMany|ManyToMany|ElementCollection|ManyToOne|OneToOne)\b(\s*\((?:[^()]|\([^()]*\))*\))?")
    for name, (p, t) in _entity_classes(root).items():
        mask = java_code_mask(t)
        ext = re.search(rf"\bclass\s+{re.escape(name)}(?:<[^>]*>)?\s+extends\s+([\w.]+)", mask)
        parents[name] = ext.group(1).rsplit(".", 1)[-1] if ext else None
        attrs = {}
        for m in rel_rx.finditer(mask):
            kind, args = m.group(1), m.group(2) or ""
            lazy = re.search(r"fetch\s*=\s*(?:[\w.]*\.)?LAZY\b", args) is not None
            eager = re.search(r"fetch\s*=\s*(?:[\w.]*\.)?EAGER\b", args) is not None
            many = kind in ("OneToMany", "ManyToMany", "ElementCollection")
            if (many and eager) or (not many and not lazy):
                continue
            rest = mask[m.end():m.end() + 600]
            d = re.match(r"(?:\s*@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?)*\s*(?:(?:public|protected|private)\s+)?(?:final\s+)?"
                         r"[\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*\s+(\w+)\s*(\(\s*\))?", rest)
            if not d:
                continue
            attr = d.group(1)
            if d.group(2) and re.match(r"(?:get|is)[A-Z]", attr):
                getter = attr
            else:
                getter = "get" + attr[0].upper() + attr[1:]
            attrs[getter] = "many" if many else "one"
        own[name] = attrs
    out = {}
    for name in own:
        merged, n, seen = {}, name, set()
        while n in own and n not in seen:
            seen.add(n)
            for k, v in own[n].items():
                merged.setdefault(k, v)
            n = parents.get(n)
        out[name] = merged
    return out


_DETACH_RX = re.compile(r"(?:\b(?:\w*[eE]ntity[mM]anager\w*|em|session|\w*Session)\s*\.\s*(?:clear|detach|evict|close)\s*\("
                        r"|(?<![\w.])(?:this\s*\.\s*)?\w*(?:[cC]lear|[dD]etach)\w*\s*\(|\bTestTransaction\s*\.\s*end\s*\()")


def fix_detached_lazy_assertions(root: Path) -> tuple[list[str], list[str]]:
    """Tests that assert OpenJPA's detach semantics: after clear()/detach() an attribute that was not loaded reads as
    null (OpenJPA). Hibernate keeps an uninitialized collection/proxy there; asserting on it throws
    LazyInitializationException. The Hibernate way to assert "not loaded":
    assertThat(x.getChildren()).isNull() -> assertThat(Hibernate.isInitialized(x.getChildren())).isFalse()
    (a lazy to-one: null or not initialized - OpenJPA gave null for both). Only for entities loaded before the
    clear()/detach() and assertions on lazy associations."""
    changes, todo = [], []
    lazy = _lazy_associations(root)
    if not any(lazy.values()):
        return changes, todo
    for p in java_sources(root):
        if "/src/test/" not in p.as_posix():
            continue
        t = read(p) or ""
        if "isNull" not in t and "assertNull" not in t:
            continue
        mask = java_code_mask(t)
        edits = []

        def info(var: str, getter: str, at: int):
            before = mask[:at]
            typ = _declared_type(before, var)
            ent = re.sub(r"<.*", "", typ or "").rsplit(".", 1)[-1]
            kind = lazy.get(ent, {}).get(getter)
            if not kind:
                return None
            assigns = list(re.finditer(rf"(?<![\w.$]){re.escape(var)}\s*=(?!=)\s*([^;]*);", before))
            if not assigns:
                return None
            a = assigns[-1]
            if re.match(r"\s*new\b", a.group(1)) or "(" not in a.group(1) or not _DETACH_RX.search(before[a.end():]):
                return None
            return kind

        for m in re.finditer(r"\bassertThat\s*\(\s*([\w$]+)\s*\.\s*(get\w+)\s*\(\s*\)\s*\)((?:\s*\.\s*(?:as|describedAs|withFailMessage|"
                             r"overridingErrorMessage)\s*\([^;]*?\))*)\s*\.\s*isNull\s*\(\s*\)", mask):
            kind = info(m.group(1), m.group(2), m.start())
            if not kind:
                continue
            call = f"{m.group(1)}.{m.group(2)}()"
            chain = t[m.start(3):m.end(3)]
            rep = (f"assertThat(Hibernate.isInitialized({call})){chain}.isFalse()" if kind == "many"
                   else f"assertThat({call} == null || !Hibernate.isInitialized({call})){chain}.isTrue()")
            edits.append((m.start(), m.end(), rep, None))
        for m in re.finditer(r"\b((?:Assert|Assertions)\s*\.\s*)?assertNull\s*\(", mask):
            c0 = m.end() - 1
            c1 = _match_close(mask, c0)
            args = _split_top(mask, c0 + 1, c1, ",")
            hit = None
            for a, b in args:
                vm = re.fullmatch(r"\s*([\w$]+)\s*\.\s*(get\w+)\s*\(\s*\)\s*", mask[a:b])
                if vm:
                    hit = (a, b, vm)
            if not hit or len(args) > 2:
                continue
            kind = info(hit[2].group(1), hit[2].group(2), m.start())
            if not kind:
                continue
            call = f"{hit[2].group(1)}.{hit[2].group(2)}()"
            expr = f"Hibernate.isInitialized({call})" if kind == "many" else f"{call} == null || !Hibernate.isInitialized({call})"
            method = "assertFalse" if kind == "many" else "assertTrue"
            parts = [expr if (a, b) == hit[:2] else t[a:b].strip() for a, b in args]
            edits.append((m.start(), c1 + 1, f"{t[m.start(1):m.end(1)] if m.group(1) else ''}{method}({', '.join(parts)})", method))
        if not edits:
            continue
        new = t
        for a, b, rep, _ in sorted(edits, reverse=True):
            new = new[:a] + rep + new[b:]
        new = add_import(new, "org.hibernate.Hibernate")
        for method in {e[3] for e in edits if e[3]}:
            for cls in ("org.junit.Assert", "org.junit.jupiter.api.Assertions"):
                if re.search(rf"import\s+static\s+{re.escape(cls)}\.assertNull\s*;", new) and \
                        not re.search(rf"import\s+static\s+{re.escape(cls)}\.(?:{method}|\*)\s*;", new):
                    new = re.sub(rf"(import\s+static\s+{re.escape(cls)}\.assertNull\s*;)", rf"\1\nimport static {cls}.{method};", new, count=1)
        if not re.search(r"(?<![\w.])assertNull\s*\(", java_code_mask(new)):
            new = re.sub(r"(?m)^import\s+static\s+[\w.]+\.assertNull\s*;[ \t]*\r?\n", "", new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {len(edits)} assertion(s) on lazy associations after clear()/detach(): null -> "
                           f"Hibernate.isInitialized(..) (OpenJPA nulled unloaded attributes on detach, Hibernate keeps them "
                           f"uninitialized)")
    return changes, todo


# --------------------------------------------------------------------------- #
# Entities in the web layer: OpenJPA detached them when the transaction ended
# --------------------------------------------------------------------------- #
_HIBERNATE_JSON_CLASS = "HibernateJsonConfiguration"
# (Hibernate major, Jackson 3) -> (groupId, artifactId, module class) - all managed by the Jackson BOM Boot imports
_HIBERNATE_JSON_MODULES = {
    (5, False): ("com.fasterxml.jackson.datatype", "jackson-datatype-hibernate5", "com.fasterxml.jackson.datatype.hibernate5.Hibernate5Module"),
    (6, False): ("com.fasterxml.jackson.datatype", "jackson-datatype-hibernate6", "com.fasterxml.jackson.datatype.hibernate6.Hibernate6Module"),
    (7, False): ("com.fasterxml.jackson.datatype", "jackson-datatype-hibernate7", "com.fasterxml.jackson.datatype.hibernate7.Hibernate7Module"),
    (7, True): ("tools.jackson.datatype", "jackson-datatype-hibernate7", "tools.jackson.datatype.hibernate7.Hibernate7Module"),
}
_HIBERNATE_JSON_FQCN_RX = re.compile(r"\b(?:com\.fasterxml\.jackson|tools\.jackson)\.datatype\.hibernate(?:4|5|6|7)(?:\.jakarta)?"
                                     r"\.Hibernate(?:4|5|5Jakarta|6|7)Module\b")
_HIBERNATE_JSON_SIMPLE_RX = re.compile(r"(?<![\w.])Hibernate(?:4|5|5Jakarta|6|7)Module\b")
_HIBERNATE_JSON_DEP_RX = re.compile(r"(com\.fasterxml\.jackson\.datatype|tools\.jackson\.datatype)(\s*</groupId>\s*<artifactId>\s*|:)"
                                    r"jackson-datatype-hibernate(?:4|5-jakarta|5|6|7)(?![\w-])")
_VIEW_SUFFIXES = (".html", ".htm", ".jsp", ".jspx", ".tag", ".xhtml", ".ftl", ".ftlh", ".ftlx", ".mustache", ".peb", ".pebble",
                  ".vm", ".jte", ".gsp", ".tpl")


def _hibernate_json_java(pkg: str, module_fqcn: str) -> str:
    simple = module_fqcn.rsplit(".", 1)[1]
    imports = sorted([module_fqcn, "org.springframework.context.annotation.Bean",
                      "org.springframework.context.annotation.Configuration"])
    return "\n".join([
        f"package {pkg};", "", *[f"import {i};" for i in imports], "",
        "/**",
        " * Added by spring-migrate: entities in JSON as with OpenJPA. OpenJPA detached entities when the transaction ended and",
        " * wrote the lazy associations it had not loaded as null. Hibernate keeps proxies and uninitialized collections there:",
        ' * Jackson fails on them ("No serializer found for class ...ByteBuddyInterceptor") or, with an open EntityManager,',
        " * loads them while writing. This module writes what was not loaded as null, as before, and loaded associations as",
        " * usual. JPA @Transient getters stay in the JSON (the module would leave them out by default).",
        " */",
        "@Configuration(proxyBeanMethods = false)",
        f"public class {_HIBERNATE_JSON_CLASS} {{",
        "",
        "    @Bean",
        f"    {simple} hibernateJsonModule() {{",
        f"        {simple} module = new {simple}();",
        f"        module.disable({simple}.Feature.USE_TRANSIENT_ANNOTATION);",
        "        return module;",
        "    }",
        "}", ""])


def _align_hibernate_json_module(root: Path, hibernate: int, jackson3: bool) -> list[str]:
    """jackson-datatype-hibernate5/5-jakarta/6 (generated by this tool or the project's own) -> the module for the Hibernate
    and Jackson the stage runs on: Hibernate5Module needs javax.persistence and Hibernate 5, Hibernate 7 has its own
    module, and on Boot 4 it is the Jackson 3 one (tools.jackson) unless the application stays on Jackson 2."""
    changes = []
    group, art, fqcn = _HIBERNATE_JSON_MODULES[(hibernate, jackson3)]
    simple = fqcn.rsplit(".", 1)[1]
    for bf in build_files(root):
        t = read(bf) or ""
        if "jackson-datatype-hibernate" not in t:
            continue
        new = _HIBERNATE_JSON_DEP_RX.sub(lambda m: f"{group}{m.group(2)}{art}", t)
        if new != t and bf.name == "pom.xml":       # a version pinned for the old module does not exist for the new one
            new = re.sub(r"(<artifactId>\s*" + re.escape(art) + r"\s*</artifactId>)\s*<version>[^<]*</version>", r"\1", new)
        elif new != t:
            new = re.sub(r"(['\"]" + re.escape(f"{group}:{art}") + r"):[^'\"]+(['\"])", r"\1\2", new)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: Jackson's Hibernate module -> {group}:{art} (the module for Hibernate {hibernate}"
                           f"{' and Jackson 3' if jackson3 else ''})")
    for p in java_sources(root):
        t = read(p) or ""
        if not _HIBERNATE_JSON_SIMPLE_RX.search(t):
            continue
        olds = {m.group(0) for m in _HIBERNATE_JSON_FQCN_RX.finditer(t)} - {fqcn}
        if not olds and not re.search(r"import\s+" + re.escape(fqcn) + r"\s*;", t):
            continue                                  # a class of the project's own with that name, or nothing to do
        imp_rx = re.compile(r"(?m)^[ \t]*import\s+" + _HIBERNATE_JSON_FQCN_RX.pattern + r"\s*;[ \t]*\n")
        new = imp_rx.sub("", t) if olds else t
        new = _HIBERNATE_JSON_SIMPLE_RX.sub(simple, _HIBERNATE_JSON_FQCN_RX.sub(fqcn, new))
        if olds and imp_rx.search(t):
            new = add_import(new, fqcn)               # where the import order puts it
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {simple} - the Jackson module for Hibernate {hibernate}"
                           f"{' and Jackson 3' if jackson3 else ''}")
    return changes


def _servlet_mvc(root: Path, closure: set[Path]) -> bool:
    """Spring MVC in a servlet container: where Boot registers its OpenEntityManagerInViewInterceptor for Hibernate."""
    builds = "".join(read(module_build_file(m)) or "" for m in closure)
    return re.search(r"spring-boot-starter-(?:web|webmvc|data-rest|hateoas)\b|spring-webmvc\b", builds) is not None


def _lazy_null_checks(t: str, lazy: dict[str, dict[str, str]]) -> tuple[str, int]:
    """x.getLazy() == null / != null (and Objects.isNull/nonNull, Optional.ofNullable) in code that runs after the
    transaction: OpenJPA read an association it had not loaded as null there, Hibernate as an uninitialized proxy or
    collection that throws LazyInitializationException when used. The check gets Hibernate.isInitialized(..) - the
    same answer as before, also for entities created with new."""
    mask = java_code_mask(t)
    edits = []

    def lazy_call(var: str, getter: str, at: int) -> bool:
        typ = _declared_type(mask[:at], var)
        ent = re.sub(r"<.*", "", typ or "").rsplit(".", 1)[-1]
        return bool(lazy.get(ent, {}).get(getter))

    call = r"([A-Za-z_$][\w$]*)\s*\.\s*(get[A-Z]\w*)\s*\(\s*\)"
    for m in re.finditer(r"(?<![\w$.])" + call + r"\s*(==|!=)\s*null\b(?!\s*(?:\|\||&&)\s*!?\s*Hibernate\s*\.)"
                         r"|(?<![\w$.])null\s*(==|!=)\s*" + call + r"(?!\s*(?:\|\||&&)\s*!?\s*Hibernate\s*\.)"
                         r"|\bObjects\s*\.\s*(isNull|nonNull)\s*\(\s*" + call + r"\s*\)", mask):
        if m.group(1):
            var, getter, null = m.group(1), m.group(2), m.group(3) == "=="
        elif m.group(5):
            var, getter, null = m.group(5), m.group(6), m.group(4) == "=="
        else:
            var, getter, null = m.group(8), m.group(9), m.group(7) == "isNull"
        if lazy_call(var, getter, m.start()):
            c = f"{var}.{getter}()"
            edits.append((m.start(), m.end(), f"({c} == null || !Hibernate.isInitialized({c}))" if null
                          else f"({c} != null && Hibernate.isInitialized({c}))"))
    for m in re.finditer(r"\bOptional\s*\.\s*ofNullable\s*\(\s*" + call + r"\s*\)(?!\s*\.\s*filter\s*\(\s*Hibernate\s*::)", mask):
        if lazy_call(m.group(1), m.group(2), m.start()):
            edits.append((m.end(), m.end(), ".filter(Hibernate::isInitialized)"))
    if not edits:
        return t, 0
    new = t
    for a, b, rep in sorted(edits, reverse=True):
        new = new[:a] + rep + new[b:] if b > a else new[:a] + rep + new[a:]
    return add_import(new, "org.hibernate.Hibernate"), len(edits)


def fix_entity_json(root: Path, hibernate: int, from_openjpa: bool | None = None) -> tuple[list[str], list[str]]:
    """Entities used in the web layer after the transaction, verified over HTTP on OpenJPA 3.2 against Hibernate 5.6, 6.6
    and 7.4. OpenJPA had no open EntityManager in the web request (Boot registers one only for Hibernate) and read lazy
    associations it had not loaded as null. After the switch, without changes, an entity with a lazy to-one in a JSON
    answer fails (Jackson cannot write Hibernate's proxy), lazy collections are loaded while writing (null became []),
    and a change made to an entity in a controller is written by any later transaction of the same request.
    - spring.jpa.open-in-view=false (servlet MVC applications, no setting and no own registration): entities detach when
      the transaction ends, as with OpenJPA - Hibernate's recommended setting.
    - Jackson's Hibernate module for applications that write JSON (Hibernate 5/6/7, Jackson 2/3, versions from Boot's
      BOM), with @Transient getters kept: what was not loaded is written as null, the JSON is OpenJPA's.
    - Controllers: null checks of lazy associations get Hibernate.isInitialized(..) (same answer as with OpenJPA).
    - Views that read lazy associations are reported (they rendered null, now they throw).
    The module also follows the Hibernate/Jackson version in later stages (also when the project brought its own)."""
    changes, todo = [], []
    builds = "".join(read(b) or "" for b in build_files(root))
    jackson3 = hibernate >= 7 and not re.search(r"spring-boot(?:-starter)?-jackson2\b", builds)
    if hibernate >= 6:
        changes += _align_hibernate_json_module(root, hibernate, jackson3)
    if not (migrated_from_openjpa(root) if from_openjpa is None else from_openjpa):
        return changes, todo
    entities = _entity_classes(root)
    if not entities:
        return changes, todo
    lazy = _lazy_associations(root)
    group, art, fqcn = _HIBERNATE_JSON_MODULES[(hibernate, jackson3)]
    srcs = list(java_sources(root, main_only=True))
    own_osiv = any(re.search(r"OpenEntityManagerInView(?:Filter|Interceptor)", read(p) or "") for p in srcs) or any(
        "OpenEntityManagerInView" in (read(p) or "") for p in walk(root) if p.name == "web.xml")
    state = read_state(root)
    done = state.get("entity_json") or {}
    views_seen: set[Path] = set()
    controllers_seen: set[Path] = set()
    json_modules = None     # modules whose sources already register a Hibernate Jackson module (one pass, not per app)
    boot_json: dict[Path, bool] = {}
    for mod, pkg, app in boot_apps(root):
        closure = _module_closure(root, mod)
        ents = {n for n, (p, _) in entities.items() if module_of(p, root) in closure}
        lazy_here = {n: lazy[n] for n in ents if lazy.get(n)}
        mod_srcs = [p for p in srcs if module_of(p, root) in closure]
        if lazy_here and pkg and mod not in boot_json:
            boot_json[mod] = _uses_boot_json(root, mod)
        if lazy_here and pkg and boot_json[mod]:
            target = app.parent / f"{_HIBERNATE_JSON_CLASS}.java"
            key = rel(target, root)
            if json_modules is None:
                json_modules = {module_of(p, root) for p in srcs if _HIBERNATE_JSON_SIMPLE_RX.search(read(p) or "")}
            has_module = bool(json_modules & closure)
            if not has_module and key not in done.get("json", []):
                write_file(target, _hibernate_json_java(pkg, fqcn))
                bf = module_build_file(mod)
                if bf:
                    bt = read(bf) or ""
                    write_if_changed(bf, bt, build_add_dep(bf, bt, group, art))
                changes.append(f"{key}: entities in JSON as with OpenJPA - {art} writes lazy associations that were not "
                               f"loaded as null (Jackson failed on Hibernate's proxies: {', '.join(sorted(lazy_here)[:4])}"
                               f"{', ...' if len(lazy_here) > 4 else ''} have lazy associations)")
                done.setdefault("json", []).append(key)
        if own_osiv or not _servlet_mvc(root, closure):
            continue
        cfgs = [f for f in config_files(root, include_test=False) if module_of(f, root) == mod]
        values = [v for v in (ConfigFile(f).get("spring.jpa.open-in-view") for f in cfgs) if v is not None]
        key2 = rel(mod / "src/main/resources", root) if mod != root else "src/main/resources"
        if not values and key2 not in done.get("osiv", []):
            c = main_config(root, mod)
            c.put("spring.jpa.open-in-view", "false",
                  comment="spring-migrate: entities detach when the transaction ends, as with OpenJPA (Boot keeps an "
                          "EntityManager open for the whole web request with Hibernate)")
            if c.save():
                changes.append(f"{rel(c.path, root)}: spring.jpa.open-in-view=false - OpenJPA had no EntityManager open "
                               f"during the web request; with it, Hibernate writes changes made to entities in controllers at "
                               f"the next transaction of the request and loads lazy associations while rendering")
            done.setdefault("osiv", []).append(key2)
            values = ["false"]
        if not values or any(str(v).strip().lower() != "false" for v in values) or not lazy_here:
            continue
        for p in mod_srcs:                        # controllers run outside the service transactions
            if p in controllers_seen:             # a module shared by several applications: once
                continue
            controllers_seen.add(p)
            t = read(p) or ""
            mask = java_code_mask(t)
            if not re.search(r"@(?:[\w.]+\.)?(?:Rest)?Controller\b", mask) or re.search(
                    r"@(?:[\w.]+\.)?Transactional\b|\bTransactionTemplate\b|\bTransactionStatus\b", mask):
                continue
            new, n = _lazy_null_checks(t, lazy)
            if n and write_if_changed(p, t, new):
                changes.append(f"{rel(p, root)}: {n} null check(s) of lazy associations -> Hibernate.isInitialized(..) - "
                               f"OpenJPA read an association it had not loaded as null after the transaction, Hibernate "
                               f"throws LazyInitializationException when it is used")
        props = "|".join(sorted({re.escape(g[3].lower() + g[4:]) for n in lazy_here for g in lazy_here[n]}))
        prop_rx = re.compile(r"\??\.\s*(" + props + r")\b")
        sel_rx = re.compile(r"\s*(" + props + r")\b")              # Thymeleaf *{children} on th:object
        for f in walk(mod / "src/main"):
            if f.suffix.lower() not in _VIEW_SUFFIXES or f in views_seen or "/node_modules/" in f.as_posix():
                continue
            views_seen.add(f)
            vt = read(f) or ""
            hits = []
            for em in re.finditer(r"(\$\{|\*\{|#\{|\{\{|<%=)([^{}]{0,300}?)(?:\}|%>)", vt):
                pm = prop_rx.search(em.group(2)) or (sel_rx.match(em.group(2)) if em.group(1) == "*{" else None)
                if pm:
                    hits.append((vt.count("\n", 0, em.start()) + 1, em.group(0).strip()[:60], pm.group(1)))
            if hits:
                more = sorted({h[0] for h in hits[1:]} - {hits[0][0]})
                todo.append(f"{rel(f, root)}:{hits[0][0]}: the view reads `{hits[0][1]}` - {hits[0][2]} is a lazy association"
                            f"{' (also ' + ', '.join(sorted({h[2] for h in hits[1:]} - {hits[0][2]})) + ')' if any(h[2] != hits[0][2] for h in hits) else ''}"
                            f"{', more on line ' + ', '.join(map(str, more[:5])) if more else ''}: OpenJPA rendered null when the "
                            f"transaction had not loaded it, Hibernate throws LazyInitializationException "
                            f"(spring.jpa.open-in-view=false, as OpenJPA had no EntityManager open in views) - load it in the "
                            f"service call that returns the entity (join fetch / @EntityGraph) if the view needs it")
    if done != (state.get("entity_json") or {}):
        write_state(root, entity_json=done)
    return changes, todo


def fix_openjpa_code_leftovers(root: Path) -> tuple[list[str], list[str]]:
    """All the code-level fixes above, in order."""
    changes, todo = [], []
    for fn in (fix_entity_proxy_safety, fix_id_literal_types, fix_positional_collection_order, fix_provider_branches,
               fix_openjpa_message_assertions, fix_detached_lazy_assertions, report_treeset_sorting, fix_openjpa_leftover_config):
        c, t = fn(root)
        changes += c
        todo += t
    return changes, todo


def _boot_hikari_config(root: Path) -> "ConfigFile | None":
    """The main configuration file to put spring.datasource.hikari.* into - only when the DataSource is Spring Boot's
    auto-configured Hikari pool (spring.datasource.url set, no JNDI/other pool type, no DataSource @Bean in the project)."""
    defs = []
    for f in config_files(root, include_test=False):
        cf = ConfigFile(f)
        keys = {e["key"]: str(e.get("value") or "") for e in cf.entries()}
        if keys.get("spring.datasource.jndi-name") or ("spring.datasource.type" in keys and "Hikari" not in keys["spring.datasource.type"]):
            return None
        if "spring.datasource.url" in keys or "spring.datasource.hikari.jdbc-url" in keys:
            defs.append(f)
    if not defs:
        return None
    bean = re.compile(r"@Bean\b[^;{]*?\b(?:[\w.]*\.)?(?:DataSource|HikariDataSource|AbstractRoutingDataSource)\s+\w+\s*\(")
    if any(bean.search(read(p) or "") for p in java_sources(root, main_only=True)):
        return None
    return main_config(root, module_of(defs[0], root))


def fix_openjpa_query_flush(root: Path, settings: dict | None = None) -> tuple[list[str], list[str]]:
    """OpenJPA's FlushBeforeQueries=false / IgnoreChanges=true: queries never flush pending changes (code may persist,
    query, and fill the entity afterwards). Hibernate's equivalent: flush mode COMMIT (verified on Hibernate 6.6/7.4)."""
    changes, todo = [], []
    s = settings if settings is not None else original_openjpa_settings(root)
    no_flush = s.get("openjpa.FlushBeforeQueries", "").lower() == "false" or s.get("openjpa.IgnoreChanges", "").lower() == "true"
    if s.get("openjpa.FlushBeforeQueries", "").lower() == "with-connection":
        todo.append("openjpa.FlushBeforeQueries=with-connection has no exact Hibernate equivalent - check queries that run "
                    "between persist() and filling the entity")
    iso = s.get("openjpa.jdbc.TransactionIsolation", "")
    if iso and iso.lower() not in ("default", "none") and not iso.startswith("${"):
        level = _OJ_ISO.get(iso.lower()) or "TRANSACTION_" + iso.upper().replace("-", "_")
        cfg = _boot_hikari_config(root)
        if cfg is None:
            todo.append(f"openjpa.jdbc.TransactionIsolation={iso}: set it where the DataSource is created (the project does "
                        f"not use Spring Boot's DataSource auto-configuration) - e.g. HikariConfig.setTransactionIsolation(\"{level}\") "
                        f"(hibernate.connection.isolation does not apply to a Spring-managed DataSource)")
        elif cfg.get("spring.datasource.hikari.transaction-isolation") is None:
            cfg.put("spring.datasource.hikari.transaction-isolation", level,
                    comment=f"spring-migrate: OpenJPA ran every connection with TransactionIsolation={iso}")
            if cfg.save():
                changes.append(f"{rel(cfg.path, root)}: spring.datasource.hikari.transaction-isolation={level} "
                               f"(openjpa.jdbc.TransactionIsolation={iso})")
    if s.get("openjpa.PostLoadOnMerge", "").lower() == "true":
        post = sorted({rel(p, root) for p in java_sources(root, main_only=True) if re.search(r"@(?:javax\.persistence\.|jakarta\.persistence\.)?PostLoad\b", read(p) or "")})
        if post:
            todo.append(f"openjpa.PostLoadOnMerge=true: Hibernate calls @PostLoad on merge() only when it loads the entity from the "
                        f"database (not for an instance already in the persistence context) - check the @PostLoad logic in "
                        f"{', '.join(post[:4])} where it must run after merge()")
    if not no_flush:
        return changes, todo
    found = _persistence_module(root)
    existing = [p for p in java_sources(root, main_only=True) if p.name == "OpenJpaSemanticsIntegrator.java"]
    mod = module_of(existing[0], root) if existing else (found[0] if found else root)
    hp = mod / "src/main/resources/hibernate.properties"
    hpt = read(hp) or "" if hp.exists() else ""
    if not re.search(r"(?m)^\s*org\.hibernate\.flushMode\s*[=:]", hpt):
        add = ("# spring-migrate: OpenJPA FlushBeforeQueries=false / IgnoreChanges=true - queries do not flush pending changes;\n"
               "# changes are written at commit or an explicit flush()\n"
               "org.hibernate.flushMode=COMMIT\n")
        hp.parent.mkdir(parents=True, exist_ok=True)
        write_file(hp, (hpt.rstrip("\n") + "\n\n" if hpt.strip() else "") + add)
        changes.append(f"{rel(hp, root)}: org.hibernate.flushMode=COMMIT (OpenJPA FlushBeforeQueries=false / IgnoreChanges=true)")
    for f in config_files(root, include_test=False) + [x for x in walk(root) if x.name == "persistence.xml" and "/src/main/" in x.as_posix()]:
        t = read(f) or ""
        m = re.search(r"org\.hibernate\.flushMode[\"']?\s*(?:[=:]|value\s*=\s*\")\s*\"?(\w+)", t)
        if m and m.group(1).upper() != "COMMIT":
            todo.append(f"BLOCKING: {rel(f, root)} sets org.hibernate.flushMode={m.group(1)}, which overrides hibernate.properties - "
                        f"OpenJPA ran with FlushBeforeQueries=false; use COMMIT")
    return changes, todo


def openjpa_present(result: dict) -> bool:
    f = result["findings"]
    return any(f[k].hits for k in ("openjpa-deps", "openjpa-persistence-xml", "openjpa-spring-adapter", "openjpa-api"))


def openjpa_inventory(root: Path) -> dict:
    sym: dict[str, list] = {}
    imp = re.compile(r"import\s+(?:static\s+)?org\.apache\.openjpa[\w.]*?\.(\w+|\*)\s*;")
    word = re.compile(r"\b(OpenJPA\w+)\b")
    for p in walk(root):
        if p.suffix not in (".java", ".kt", ".groovy"):
            continue
        text = read(p) or ""
        for i, line in enumerate(text.splitlines(), 1):
            for m in list(imp.finditer(line)) + ([] if line.lstrip().startswith("import") else list(word.finditer(line))):
                sym.setdefault(m.group(1), []).append((rel(p, root), i))
    return sym


def idgen_inventory(root: Path) -> list[tuple]:
    rows = []
    cls_rx = re.compile(r"\bclass\s+(\w+)")
    gv_rx = re.compile(r"@GeneratedValue(?:\s*\(([^)]*)\))?")
    for p in walk(root):
        if p.suffix != ".java":
            continue
        text = read(p) or ""
        if "@GeneratedValue" not in text:
            continue
        cm = cls_rx.search(text)
        for i, line in enumerate(text.splitlines(), 1):
            m = gv_rx.search(line)
            if m:
                args = m.group(1) or ""
                st = re.search(r"GenerationType\.(\w+)|strategy\s*=\s*(\w+)", args)
                gen = re.search(r'generator\s*=\s*"([^"]+)"', args)
                rows.append((cm.group(1) if cm else p.stem, (st.group(1) or st.group(2)) if st else "AUTO (default)",
                             gen.group(1) if gen else "-", f"{rel(p, root)}:{i}"))
    return rows


def openjpa_section(root: Path) -> list[str]:
    out = ["## OpenJPA -> Hibernate", ""]
    out += ["#" + l if l.startswith("## ") else l for l in render_provider_profiles(jpa_provider_profiles(root))]
    inv = openjpa_inventory(root)
    if inv:
        out += ["### OpenJPA API still referenced in code (manual)", "", "| Symbol | Uses | Closest replacement |", "|---|---|---|"]
        for name, hits in sorted(inv.items(), key=lambda kv: -len(kv[1])):
            out.append(f"| `{name}` | {len(hits)} (e.g. `{hits[0][0]}:{hits[0][1]}`) | {OPENJPA_SUGGEST.get(name, 'no mechanical equivalent - rewrite with JPA / Hibernate API')} |")
        out.append("")
    ids = idgen_inventory(root)
    if ids:
        out += ["### Entities with generated IDs (check sequences/tables before go-live)", "", "| Entity | Strategy | Generator | Location |", "|---|---|---|---|"]
        out += [f"| {a} | {b} | {c} | `{d}` |" for a, b, c, d in ids[:60]]
        out.append("")
    out += ["### What to verify"] + [""] + [f"- {c}" for c in OPENJPA_CHECKLIST] + [""]
    return out


# --------------------------------------------------------------------------- #
# Source editing helpers (Java text, build files, Spring config files)
# --------------------------------------------------------------------------- #
def write_if_changed(p: Path, old: str, new: str) -> bool:
    if new != old:
        write_file(p, new)
        return True
    return False


def skip_java_literal(text: str, i: int) -> int:
    """i points at a quote; return the index just after the literal (handles text blocks)."""
    q = text[i]
    if q == '"' and text.startswith('"""', i):
        j = text.find('"""', i + 3)
        while j != -1 and text[j - 1] == "\\":
            j = text.find('"""', j + 1)
        return len(text) if j == -1 else j + 3
    j = i + 1
    while j < len(text):
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == q or text[j] == "\n":
            return j + 1
        j += 1
    return j


def balanced(text: str, i: int, open_ch="(", close_ch=")") -> int:
    """i points at open_ch; return index of the matching close_ch (string/char literals and comments skipped), or -1."""
    depth, j = 0, i
    while j < len(text):
        c = text[j]
        if c in "\"'":
            j = skip_java_literal(text, j)
            continue
        if text.startswith("//", j):
            j = text.find("\n", j)
            if j == -1:
                return -1
            continue
        if text.startswith("/*", j):
            j = text.find("*/", j)
            if j == -1:
                return -1
            j += 2
            continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return -1


def split_top_level(s: str, sep=",") -> list[str]:
    parts, depth, cur, j = [], 0, [], 0
    while j < len(s):
        c = s[j]
        if c in "\"'":
            k = skip_java_literal(s, j)
            cur.append(s[j:k]); j = k
            continue
        if c in "([{<":
            depth += 1
        elif c in ")]}>":
            depth -= 1
        if c == sep and depth == 0:
            parts.append("".join(cur)); cur = []
        else:
            cur.append(c)
        j += 1
    if "".join(cur).strip():
        parts.append("".join(cur))
    return [p.strip() for p in parts]


def annotation_spans(text: str, name: str):
    """Yield (start, end, args or None) for every @name / @name(...) annotation (simple or qualified name)."""
    for m in re.finditer(r"@(?:[\w.]+\.)?" + re.escape(name) + r"\b(?!\.)", text):
        j = m.end()
        k = j
        while k < len(text) and text[k] in " \t":
            k += 1
        if k < len(text) and text[k] == "(":
            e = balanced(text, k)
            if e == -1:
                continue
            yield m.start(), e + 1, text[k + 1:e]
        else:
            yield m.start(), j, None


def ann_attr(args: str | None, key: str) -> str | None:
    """Value of key=... in annotation args (raw text); 'value' also matches a bare single argument."""
    if args is None:
        return None
    for part in split_top_level(args):
        m = re.match(r"(\w+)\s*=\s*(.*)$", part, re.S)
        if m and m.group(1) == key:
            return m.group(2).strip()
        if not m and key == "value":
            return part.strip()
    return None


def unquote_java(s: str | None) -> str | None:
    if s is None:
        return None
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def java_imports(text: str) -> list[str]:
    return re.findall(r"^\s*import\s+(?:static\s+)?([\w.*]+)\s*;", text, re.M)


def add_import(text: str, fqcn: str) -> str:
    simple = fqcn.rsplit(".", 1)[-1]
    pkg = fqcn.rsplit(".", 1)[0]
    imps = java_imports(text)
    if fqcn in imps or f"{pkg}.*" in imps:
        return text
    if any(i.rsplit(".", 1)[-1] == simple for i in imps):
        return text  # a different class with that simple name is imported; caller should use the FQCN
    m = list(re.finditer(r"^[ \t]*import\s+(static\s+)?([\w.*]+)\s*;[ \t]*\n", text, re.M))
    line = f"import {fqcn};\n"
    plain = [x for x in m if not x.group(1)]
    if plain:
        # keep the existing order (checkstyle ImportOrder/CustomImportOrder, spotless importOrder): insert before the first
        # larger import of the same top-level package group, else after the last smaller one of that group
        top = fqcn.split(".")[0]
        same = [x for x in plain if x.group(2).split(".")[0] == top]
        names = [x.group(2) for x in plain]
        if names == sorted(names) or same:
            group = same or plain
            nxt = next((x for x in group if x.group(2) > fqcn), None)
            if nxt is not None:
                return text[:nxt.start()] + line + text[nxt.start():]
            return text[:group[-1].end()] + line + text[group[-1].end():]
        return text[:plain[-1].end()] + line + text[plain[-1].end():]
    if m:
        return text[:m[-1].end()] + line + text[m[-1].end():]
    pm = re.search(r"^\s*package\s+[\w.]+\s*;[ \t]*\n", text, re.M)
    if pm:
        return text[:pm.end()] + "\n" + line + text[pm.end():]
    return line + text


def remove_import(text: str, pattern: str) -> str:
    """Remove imports whose name matches the regex pattern (anchored)."""
    return re.sub(r"^[ \t]*import\s+(?:static\s+)?(?:" + pattern + r")\s*;[ \t]*\r?\n", "", text, flags=re.M)


def remove_annotation(text: str, name: str) -> tuple[str, int]:
    n = 0
    for s, e, _ in sorted(annotation_spans(text, name), reverse=True):
        ls = text.rfind("\n", 0, s) + 1
        le = text.find("\n", e)
        le = len(text) if le == -1 else le
        if text[ls:s].strip() == "" and text[e:le].strip() == "":
            text = text[:ls] + text[le + 1:]
        else:
            text = text[:s] + text[e:].lstrip(" ")
        n += 1
    return text, n


def uses_simple_name(text: str, simple: str) -> bool:
    body = re.sub(r"^\s*import\s+[^;]+;", "", text, flags=re.M)
    return re.search(r"\b" + re.escape(simple) + r"\b", body) is not None


def drop_unused_imports(text: str, fqcns) -> str:
    for f in fqcns:
        if not uses_simple_name(text, f.rsplit(".", 1)[-1]):
            text = remove_import(text, re.escape(f))
    return text


def persistence_pkg(text: str) -> str:
    return "jakarta.persistence" if "jakarta.persistence" in text else "javax.persistence"


def main_package(root: Path) -> tuple[str | None, Path | None]:
    """Package and source dir of the @SpringBootApplication class."""
    for p in walk(root):
        if p.suffix != ".java" or "/src/main/java/" not in p.as_posix():
            continue
        t = read(p) or ""
        if "@SpringBootApplication" in t:
            m = re.search(r"^\s*package\s+([\w.]+)\s*;", t, re.M)
            return (m.group(1) if m else None), p.parent
    return None, None


def java_sources(root: Path, main_only=False):
    for p in walk(root):
        if p.suffix == ".java" and (not main_only or "/src/main/" in p.as_posix()):
            yield p


# ---- build files ------------------------------------------------------------
def build_files(root: Path):
    for p in walk(root):
        if p.name == "pom.xml" or p.name in ("build.gradle", "build.gradle.kts"):
            yield p


def module_outputs(root: Path, *names: str) -> list[Path]:
    """Existing files or directories at these paths (relative to a module, e.g. target/x.txt) in every module of the
    build - instead of searching the whole tree (node_modules, .git, ...) for them."""
    out: list[Path] = []
    for mod in dict.fromkeys(b.parent for b in build_files(root)):
        out += [mod / n for n in names if (mod / n).exists()]
    return out


def pom_dependency_blocks(text: str):
    """(start, end, groupId, artifactId) for each <dependency> outside dependencyManagement/plugins."""
    excl = [m.span() for m in re.finditer(r"<(dependencyManagement|plugins|pluginManagement|exclusions)>.*?</\1>", text, re.S)]
    for m in re.finditer(r"[ \t]*<dependency>(?:(?!<dependency>).)*?</dependency>[ \t]*\r?\n?", text, re.S):
        if any(a <= m.start() < b for a, b in excl):
            continue
        b = m.group(0).split("<exclusions>")[0]
        yield m.start(), m.end(), _first_tag(b, "groupId"), _first_tag(b, "artifactId")


def build_has_artifact(text: str, artifact_rx: str) -> bool:
    return re.search(r"<artifactId>" + artifact_rx + r"</artifactId>|['\":]" + artifact_rx + r"['\":]", text) is not None


def build_remove_deps(p: Path, text: str, pred) -> tuple[str, list[str]]:
    """pred(groupId, artifactId) -> bool. Returns new text and removed coordinates."""
    removed = []
    if p.name == "pom.xml":
        for s, e, g, a in sorted(pom_dependency_blocks(text), reverse=True):
            if pred(g, a):
                text = text[:s] + text[e:]
                removed.append(f"{g}:{a}")
        # multi-module builds pin versions in the root's <dependencyManagement>; drop those entries as well
        def strip_managed(m):
            block, _ = _strip_blocks(m.group(0), "dependency", lambda b: "<scope>import</scope>" not in b and
                                     pred(_first_tag(b.split("<exclusions>")[0], "groupId"), _first_tag(b.split("<exclusions>")[0], "artifactId")))
            return block
        text = re.sub(r"<dependencyManagement>.*?</dependencyManagement>", strip_managed, text, flags=re.S)
        return text, removed
    out = []
    for line in text.splitlines(keepends=True):
        m = re.search(r"['\"]([\w.\-]+):([\w.\-]+)(?::[^'\"]*)?['\"]", line)
        if m and re.match(r"\s*(implementation|api|compile|runtimeOnly|compileOnly|testImplementation|testRuntimeOnly|annotationProcessor|runtime)\b", line) and pred(m.group(1), m.group(2)):
            removed.append(f"{m.group(1)}:{m.group(2)}")
            continue
        out.append(line)
    return "".join(out), removed


def pom_coords(text: str) -> tuple[str, str]:
    """(groupId, artifactId) of a POM itself (groupId inherited from <parent> when absent)."""
    own = re.sub(r"<(parent|dependencies|dependencyManagement|build|profiles|plugins|reporting)>.*?</\1>", "", text, flags=re.S)
    pm = re.search(r"<parent>(.*?)</parent>", text, re.S)
    return (_first_tag(own, "groupId") or (_first_tag(pm.group(1), "groupId") if pm else "")), _first_tag(own, "artifactId")


def reactor_coords(root: Path) -> set[tuple[str, str]]:
    """Modules of the build itself (they are never upgraded from a repository)."""
    return {pom_coords(read(p) or "") for p in walk(root) if p.name == "pom.xml"}


def reactor_ancestors(root: Path, pom: Path) -> list[Path]:
    """pom, then its parents that are part of this build (via <relativePath>, default ../pom.xml)."""
    chain, cur = [pom], pom
    coords = reactor_coords(root)
    for _ in range(10):
        t = read(cur) or ""
        pm = re.search(r"<parent>(.*?)</parent>", t, re.S)
        if not pm:
            break
        pg, pa = _first_tag(pm.group(1), "groupId"), _first_tag(pm.group(1), "artifactId")
        if (pg, pa) not in coords:
            break
        relp = re.search(r"<relativePath>([^<]*)</relativePath>", pm.group(1))
        cand = (cur.parent / (relp.group(1) if relp and relp.group(1) else "../pom.xml")).resolve()
        if cand.is_dir():
            cand = cand / "pom.xml"
        if not cand.exists() or not str(cand).startswith(str(root.resolve())) or cand in chain:
            match = next((p for p in walk(root) if p.name == "pom.xml" and pom_coords(read(p) or "") == (pg, pa)), None)
            if not match or match in chain:
                break
            cand = match
        chain.append(cand)
        cur = cand
    return chain


def reactor_text(root: Path, bf: Path) -> str:
    """A module's build file plus the in-build parents it inherits from."""
    if bf.name != "pom.xml":
        return (read(bf) or "") + (read(root / "build.gradle") or "") + (read(root / "build.gradle.kts") or "")
    return "\n".join(read(p) or "" for p in reactor_ancestors(root, bf))


def build_add_dep(p: Path, text: str, group: str, artifact: str, version: str | None = None, scope: str | None = None) -> str:
    if build_has_artifact(text, re.escape(artifact)):
        return text
    if p.name == "pom.xml":
        x = f"    <dependency>\n      <groupId>{group}</groupId>\n      <artifactId>{artifact}</artifactId>\n"
        if version:
            x += f"      <version>{version}</version>\n"
        if scope:
            x += f"      <scope>{scope}</scope>\n"
        x += "    </dependency>\n"
        return _insert_dependency(text, x)
    conf = {"runtime": "runtimeOnly", "test": "testImplementation", None: "implementation"}.get(scope, "implementation")
    coord = f"{group}:{artifact}" + (f":{version}" if version else "")
    line = f'    {conf}("{coord}")\n' if p.suffix == ".kts" else f"    {conf} '{coord}'\n"
    m = re.search(r"^dependencies\s*\{[ \t]*\n", text, re.M)
    if m:
        return text[:m.end()] + line + text[m.end():]
    return text.rstrip("\n") + "\n\ndependencies {\n" + line + "}\n"


def _top_level(text: str, tag: str) -> re.Match | None:
    """First <tag> that is a direct child of <project> (not inside dependencyManagement/build/profiles/...)."""
    nested = [m.span() for m in re.finditer(r"<(dependencyManagement|build|profiles|reporting|parent|pluginManagement)>.*?</\1>", text, re.S)]
    for m in re.finditer(r"[ \t]*<" + tag + r">", text):
        if not any(a <= m.start() < b for a, b in nested):
            return m
    return None


def pom_set_property(text: str, name: str, value: str) -> str:
    rx = re.compile(r"(<" + re.escape(name) + r">)[^<]*(</" + re.escape(name) + r">)")
    if rx.search(text):
        return rx.sub(lambda m: m.group(1) + value + m.group(2), text, count=1)
    m = _top_level(text, "properties")
    if m:
        end = text.index(">", m.end() - 1) + 1
        return text[:end] + f"\n    <{name}>{value}</{name}>" + text[end:]
    anchor = _top_level(text, "dependencyManagement") or _top_level(text, "dependencies") or _top_level(text, "build")
    pos = anchor.start() if anchor else text.rindex("</project>")
    return text[:pos] + f"  <properties>\n    <{name}>{value}</{name}>\n  </properties>\n" + text[pos:]


def pom_ensure_bom(text: str, group: str, artifact: str, version_expr: str) -> str:
    if re.search(r"<artifactId>" + re.escape(artifact) + r"</artifactId>", text):
        return text
    dep = (f"      <dependency>\n        <groupId>{group}</groupId>\n        <artifactId>{artifact}</artifactId>\n"
           f"        <version>{version_expr}</version>\n        <type>pom</type>\n        <scope>import</scope>\n      </dependency>\n")
    m = re.search(r"<dependencyManagement>\s*<dependencies>[ \t]*\n?", text)
    if m:
        return text[:m.end()] + ("" if text[m.end() - 1] == "\n" else "\n") + dep + text[m.end():]
    block = f"  <dependencyManagement>\n    <dependencies>\n{dep}    </dependencies>\n  </dependencyManagement>\n"
    anchor = _top_level(text, "dependencies") or _top_level(text, "build")
    pos = anchor.start() if anchor else text.rindex("</project>")
    return text[:pos] + block + text[pos:]


# ---- Spring config files (application*.properties / *.yml) ------------------
class ConfigFile:
    """Minimal editor for Spring Boot .properties and simple block-style YAML.
    Keys are flattened Spring-style (a.b.c, list[0]). Writes add flat keys, which Boot accepts in YAML too."""

    def __init__(self, path: Path):
        self.path = path
        self.yaml = path.suffix in (".yml", ".yaml")
        self.original = read(path) or "" if path.exists() else ""
        self.lines = self.original.splitlines()
        self.appended: dict[int, list[str]] = {}

    # parsing -> list of dicts {key, value, line, doc}
    def entries(self) -> list[dict]:
        return self._yaml_entries() if self.yaml else self._props_entries()

    def _props_entries(self):
        out, i = [], 0
        while i < len(self.lines):
            line = self.lines[i]
            s = line.strip()
            start = i
            if not s or s[0] in "#!":
                i += 1
                continue
            while line.rstrip().endswith("\\") and i + 1 < len(self.lines):
                i += 1
                line = line.rstrip()[:-1] + self.lines[i].lstrip()
            m = re.match(_PROP_KEY + r"\s*[=:\s]\s*(.*)$", line)
            if m:
                out.append({"key": m.group(1), "value": m.group(2).strip(), "line": start, "end": i, "doc": 0})
            i += 1
        return out

    def _yaml_entries(self):
        out, stack, doc = [], [], 0          # stack: (indent, keypart, kind)
        counters: dict[tuple, int] = {}
        key_rx = re.compile(r"('[^']*'|\"[^\"]*\"|[^#'\"\s][^:#]*?):(?:\s+(.*))?$")

        def path(extra=""):
            s = ""
            for _, k, _ in stack:
                s = s + k if k.startswith("[") else (s + "." + k if s else k)
            if extra:
                s = s + extra if extra.startswith("[") else (s + "." + extra if s else extra)
            return s
        for i, raw in enumerate(self.lines):
            if raw.strip() in ("---", "..."):
                doc += 1; stack = []; counters = {}
                continue
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            ind = len(raw) - len(raw.lstrip())
            body = raw.strip()
            if body == "-" or body.startswith("- "):
                while stack and (stack[-1][0] > ind or (stack[-1][0] == ind and stack[-1][2] == "item")):
                    stack.pop()
                parent = path()
                idx = counters.get((doc, parent), -1) + 1
                counters[(doc, parent)] = idx
                stack.append((ind, f"[{idx}]", "item"))
                rest = body[1:].strip()
                km = key_rx.match(rest) if rest and rest[0] not in "'\"[{" else None
                if km:
                    k = km.group(1).strip("'\"")
                    v = self._yval(km.group(2))
                    stack.append((ind + 2, k, "key"))
                    if v is not None:
                        out.append({"key": path(), "value": v, "line": i, "end": i, "doc": doc})
                else:
                    v = self._yval(rest)
                    if v is not None:
                        out.append({"key": path(), "value": v, "line": i, "end": i, "doc": doc})
                continue
            km = key_rx.match(body)
            if not km:
                continue
            while stack and stack[-1][0] >= ind:
                stack.pop()
            k = km.group(1).strip("'\"")
            v = self._yval(km.group(2))
            stack.append((ind, k, "key"))
            if v is not None:
                out.append({"key": path(), "value": v, "line": i, "end": i, "doc": doc})
        return out

    @staticmethod
    def _yval(v):
        if v is None:
            return None
        v = v.strip()
        if not v or v in ("|", ">", "|-", ">-"):
            return None
        if v[0] in "'\"":
            q = v[0]
            e = v.find(q, 1)
            return v[1:e] if e > 0 else v[1:]
        return re.sub(r"\s+#.*$", "", v)

    def get(self, key: str):
        for e in self.entries():
            if e["key"] == key:
                return e["value"]
        return None

    def keys_matching(self, rx: str) -> list[dict]:
        r = re.compile(rx)
        return [e for e in self.entries() if r.match(e["key"])]

    def remove(self, key: str) -> int | None:
        """Remove a leaf; returns its document index or None."""
        for e in self.entries():
            if e["key"] == key:
                self._delete_lines(e["line"], e["end"])
                return e["doc"]
        return None

    def _delete_lines(self, a: int, b: int):
        del self.lines[a:b + 1]
        if self.yaml:
            self._prune_empty_parents()

    def _prune_empty_parents(self):
        changed = True
        while changed:
            changed = False
            for i, raw in enumerate(self.lines):
                b = raw.strip()
                if not b or b.startswith("#") or b == "---" or not re.match(r"[^-][^:]*:\s*$", b):
                    continue
                ind = len(raw) - len(raw.lstrip())
                j = i + 1
                while j < len(self.lines) and (not self.lines[j].strip() or self.lines[j].lstrip().startswith("#")):
                    j += 1
                nxt = self.lines[j] if j < len(self.lines) else None
                nind = None if nxt is None else len(nxt) - len(nxt.lstrip())
                if nxt is None or nxt.strip() == "---" or nind < ind or (nind == ind and not nxt.lstrip().startswith("-")):
                    del self.lines[i]
                    changed = True
                    break

    def put(self, key: str, value: str, doc: int = 0, comment: str | None = None):
        if self.get(key) is not None:
            self.remove(key)
        if self.yaml:
            v = value
            if v == "" or re.search(r"^[\s*&!|>'\"%@`,\[\]{}#?:-]|: | #|\s$", v):
                v = json.dumps(v)
            line = f"{key}: {v}"
            if comment:
                line = f"# {comment}\n{line}"
        else:
            line = f"{key}={value}"
            if comment:
                line = f"# {comment}\n{line}"
        self.appended.setdefault(doc, []).append(line)

    def comment_out(self, key: str, note: str) -> bool:
        for e in self.entries():
            if e["key"] == key:
                if self.yaml:
                    self._delete_lines(e["line"], e["end"])
                    self.appended.setdefault(e["doc"], []).append(f"# TODO(spring-migrate) removed {key}={e['value']}: {note}")
                else:
                    for i in range(e["line"], e["end"] + 1):
                        self.lines[i] = "# " + self.lines[i]
                    self.lines.insert(e["line"], f"# TODO(spring-migrate): {note}")
                return True
        return False

    def text(self) -> str:
        lines = list(self.lines)
        if self.appended:
            # insert appended lines at the end of their document
            doc_ends, doc = {}, 0
            for i, l in enumerate(lines):
                if l.strip() == "---":
                    doc_ends[doc] = i
                    doc += 1
            doc_ends.setdefault(doc, len(lines))
            for d in sorted(self.appended, reverse=True):
                at = doc_ends.get(d, len(lines))
                while at > 0 and not lines[at - 1].strip():
                    at -= 1
                lines[at:at] = self.appended[d]
        s = "\n".join(lines)
        return s + "\n" if s else ""

    def save(self) -> bool:
        new = self.text()
        if new != (self.original if self.original.endswith("\n") or not self.original else self.original + "\n"):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_file(self.path, new)
            return True
        return False


def config_files(root: Path, include_test=True) -> list[Path]:
    out = []
    for p in walk(root):
        pp = p.as_posix()
        if not re.match(r"(application|bootstrap)([-.][\w-]+)?\.(properties|ya?ml)$", p.name):
            continue
        if "/src/main/resources" in pp or (include_test and "/src/test/resources" in pp) or p.parent == root or p.parent.name == "config":
            out.append(p)
    return out


def main_config(root: Path, module_dir: Path | None = None) -> ConfigFile:
    base = (module_dir or root) / "src/main/resources"
    for n in ("application.properties", "application.yml", "application.yaml"):
        if (base / n).exists():
            return ConfigFile(base / n)
    return ConfigFile(base / "application.properties")


# module_of answers per directory; forgotten when a build file appears (write_file) and after every external command
_MODULE_CACHE: dict[tuple[str, str], Path] = {}
BUILD_FILE_NAMES = ("pom.xml", "build.gradle", "build.gradle.kts")


def module_of(p: Path, root: Path) -> Path:
    """Directory of the build module that contains p."""
    key = (str(p.parent), str(root))
    hit = _MODULE_CACHE.get(key)
    if hit is not None:
        return hit
    d = p.parent
    found = root
    while d != root and d != d.parent:
        if any((d / n).exists() for n in BUILD_FILE_NAMES):
            found = d
            break
        d = d.parent
    _MODULE_CACHE[key] = found
    return found


def fs_changed():
    """Something outside the tool's own file helpers changed the tree (a build, OpenRewrite, git): forget derived answers."""
    _MODULE_CACHE.clear()


def module_build_file(mod: Path) -> Path | None:
    for n in ("pom.xml", "build.gradle", "build.gradle.kts"):
        if (mod / n).exists():
            return mod / n
    return None


def edit_build(mod: Path, fn) -> bool:
    """fn(path, text) -> new text for the module's build file."""
    bf = module_build_file(mod)
    if not bf:
        return False
    t = read(bf) or ""
    return write_if_changed(bf, t, fn(bf, t))


# ---- versions from Maven Central (with offline fallbacks) -------------------
_VERSION_CACHE: dict[str, list[str]] = {}
OFFLINE = False


# Hosts that did not answer: asked once, not again in this run. Behind a firewall that drops connections every lookup
# would otherwise wait for its timeout - dozens of lookups, many minutes without output.
_HOSTS_DOWN: dict[str, str] = {}


def http_get(url: str, timeout: float = 15) -> bytes | None:
    """GET url, or None (404, offline, host not reachable). The whole call is bounded - also a name lookup that hangs,
    which the socket timeout does not cover."""
    import threading
    import urllib.error
    import urllib.parse
    import urllib.request
    host = urllib.parse.urlsplit(url).hostname or ""
    if OFFLINE or host in _HOSTS_DOWN:
        return None
    box: dict = {}

    def get():
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                box["data"] = r.read()
        except urllib.error.HTTPError as e:
            box["status"] = e.code
        except Exception as e:      # connection refused/reset, timeout, DNS, TLS, proxy
            box["error"] = e
    t = threading.Thread(target=get, daemon=True)
    t.start()
    t.join(timeout + 10)
    if "data" in box:
        return box["data"]
    if box.get("status") in (404, 410):
        return None
    why = (f"HTTP {box['status']}" if "status" in box else str(box.get("error") or f"no answer within {timeout + 10:.0f} s"))
    _HOSTS_DOWN[host] = why
    say(f"[net] {host} is not reachable from here ({why[:120]}) - using built-in versions instead of asking it again "
        f"(--offline skips these lookups)")
    return None


def central_versions(group: str, artifact: str) -> list[str]:
    key = f"{group}:{artifact}"
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    data = http_get(f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/maven-metadata.xml")
    vs = re.findall(r"<version>([^<]+)</version>", data.decode("utf-8", "replace")) if data else []
    _VERSION_CACHE[key] = vs
    return vs


def vtuple(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v)[:4])


def latest_patch(group: str, artifact: str, line: str, fallback: str) -> str:
    """Latest GA version that starts with `line.` (e.g. 4.1 -> 4.1.3)."""
    cands = [v for v in central_versions(group, artifact)
             if v.startswith(line + ".") and re.fullmatch(r"[\d.]+", v)]
    return max(cands, key=vtuple) if cands else fallback


BOOT_FALLBACK = {"3.5": "3.5.16", "4.0": "4.0.10", "4.1": "4.1.3"}
# Release train -> Boot lines it accepts (read from spring-cloud-commons' CompatibilityVerifierProperties).
CLOUD_TRAIN = {"3.5": ("2025.0", "2025.0.3"), "4.0": ("2025.1", "2025.1.5"), "4.1": ("2025.1", "2025.1.5")}


def boot_version_for(line: str) -> str:
    return latest_patch("org.springframework.boot", "spring-boot-dependencies", line, BOOT_FALLBACK[line])


def cloud_version_for(boot_line: str) -> str:
    train, fb = CLOUD_TRAIN[boot_line]
    return latest_patch("org.springframework.cloud", "spring-cloud-dependencies", train, fb)

# --------------------------------------------------------------------------- #
# Codemods for things OpenRewrite does not migrate (run before the Boot 3.5 recipes)
# Each returns (changes, todo). They are idempotent: running twice changes nothing.
# --------------------------------------------------------------------------- #
# Boot-managed version properties that legacy projects commonly override. A Boot 2.x-era pin left in place
# overrides the version Boot 3/4 needs (e.g. mockito.version=4.x breaks on Boot 3.5).
BOOT_MANAGED_PROPS = (
    "mockito.version", "byte-buddy.version", "hibernate.version", "hibernate-validator.version", "jackson-bom.version",
    "jackson.version", "junit-jupiter.version", "spring-framework.version", "spring.version", "spring-security.version",
    "spring-data-bom.version", "spring-data-releasetrain.version", "tomcat.version", "jetty.version", "undertow.version",
    "netty.version", "reactor-bom.version", "micrometer.version", "flyway.version", "liquibase.version", "h2.version",
    "postgresql.version", "mysql.version", "mariadb.version", "lombok.version", "logback.version", "slf4j.version",
    "log4j2.version", "snakeyaml.version", "thymeleaf.version", "httpclient.version", "httpcore.version", "assertj.version",
    "hamcrest.version", "json-path.version", "kotlin.version", "kotlin-coroutines.version", "elasticsearch.version",
    "kafka.version", "spring-kafka.version", "spring-amqp.version", "rabbit-amqp-client.version", "caffeine.version",
    "ehcache3.version", "hazelcast.version", "jooq.version", "querydsl.version", "groovy.version", "jakarta-servlet.version",
    "javax-servlet.version", "selenium.version", "testcontainers.version", "awaitility.version", "jersey.version",
)


def cm_stale_version_pins(root: Path) -> tuple[list[str], list[str]]:
    changes = []
    for p in walk(root):
        t = read(p)
        if t is None:
            continue
        new = t
        if p.name == "pom.xml":
            for prop in BOOT_MANAGED_PROPS:
                new = re.sub(r"^[ \t]*<" + re.escape(prop) + r">[^<]*</" + re.escape(prop) + r">[ \t]*\r?\n", "", new, flags=re.M)
        elif p.name == "gradle.properties":
            for prop in BOOT_MANAGED_PROPS:
                new = re.sub(r"^\s*" + re.escape(prop) + r"\s*[=:].*\r?\n?", "", new, flags=re.M)
        elif p.name in ("build.gradle", "build.gradle.kts"):
            for prop in BOOT_MANAGED_PROPS:
                new = re.sub(r"^\s*(?:ext|extra)\s*\[\s*['\"]" + re.escape(prop) + r"['\"]\s*\]\s*=.*\r?\n?", "", new, flags=re.M)
        if write_if_changed(p, t, new):
            removed = [x for x in BOOT_MANAGED_PROPS if x in t and x not in new]
            changes.append(f"{rel(p, root)}: removed stale Boot-managed version pin(s): {', '.join(removed)}")
    return changes, []


# ---- ID generation ----------------------------------------------------------
_NUMERIC_ID = r"(?:java\.lang\.)?(?:Long|long|Integer|int|Short|short)|(?:java\.math\.)?(?:BigInteger|BigDecimal)"


def _datasource_kind(root: Path) -> str:
    urls = " ".join(e["value"] for f in config_files(root) for e in ConfigFile(f).entries() if "url" in e["key"].lower())
    for p in walk(root):
        if p.name == "persistence.xml":
            urls += " " + (read(p) or "")
    if re.search(r"jdbc:(mysql|mariadb|sqlserver|jtds|sybase)", urls):
        return "identity-db"
    return "sequence-db"


def _new_generator_mappings_off(root: Path) -> bool:
    for f in config_files(root):
        for e in ConfigFile(f).entries():
            if "new_generator_mappings" in e["key"] and e["value"].strip().lower() == "false":
                return True
    return False


def cm_pin_generated_ids(root: Path, mode: str = "hibernate5") -> tuple[list[str], list[str]]:
    """Make implicit id generation explicit so Hibernate 6 keeps using the existing sequence/table.
    mode 'hibernate5': reproduce Hibernate 5.6 (Boot 2.7) AUTO/SEQUENCE defaults (hibernate_sequence, increment 1).
    mode 'openjpa': reproduce OpenJPA's default table sequence (OPENJPA_SEQUENCE_TABLE)."""
    changes, todo = [], []
    identity = mode == "hibernate5" and _new_generator_mappings_off(root) and _datasource_kind(root) == "identity-db"
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if "GeneratedValue" not in t:
            continue
        pkg = persistence_pkg(t)
        new, n = t, 0
        for s, e, args in sorted(annotation_spans(t, "GeneratedValue"), reverse=True):
            strategy = (ann_attr(args, "strategy") or "AUTO").split(".")[-1]
            if ann_attr(args, "generator") or strategy not in ("AUTO", "SEQUENCE"):
                continue
            tail = new[e:e + 400]
            stop = re.search(r"[;{]", tail)
            decl = tail[:stop.end()] if stop else tail
            decl = re.sub(r"@\w+(?:\s*\([^)]*\))?", " ", decl)
            if not re.search(r"\b(?:" + _NUMERIC_ID + r")\s+\w+\s*(?:[;=]|\(\s*\))", decl):
                continue
            ind = re.match(r"[ \t]*", new[new.rfind("\n", 0, s) + 1:]).group(0)
            if mode == "openjpa":
                rep = (f'@GeneratedValue(strategy = GenerationType.TABLE, generator = "openjpa_sequence")\n{ind}'
                       f'@TableGenerator(name = "openjpa_sequence", table = "OPENJPA_SEQUENCE_TABLE", pkColumnName = "ID", '
                       f'valueColumnName = "SEQUENCE_VALUE", pkColumnValue = "0", allocationSize = 50)')
                extra = [f"{pkg}.TableGenerator"]
            elif identity:
                rep = "@GeneratedValue(strategy = GenerationType.IDENTITY)"
                extra = []
            else:
                rep = (f'@GeneratedValue(strategy = GenerationType.SEQUENCE, generator = "hibernate_sequence")\n{ind}'
                       f'@SequenceGenerator(name = "hibernate_sequence", sequenceName = "hibernate_sequence", allocationSize = 1)')
                extra = [f"{pkg}.SequenceGenerator"]
            new = new[:s] + rep + new[e:]
            for imp in [f"{pkg}.GenerationType"] + extra:
                new = add_import(new, imp)
            n += 1
        if n and write_if_changed(p, t, new):
            what = {"openjpa": "OPENJPA_SEQUENCE_TABLE (OpenJPA default)", "hibernate5": "IDENTITY" if identity else "hibernate_sequence, increment 1 (Hibernate 5 default)"}[mode]
            changes.append(f"{rel(p, root)}: pinned {n} implicit @GeneratedValue to {what}")
    if changes and mode == "openjpa":
        todo.append("ID generation now reads OpenJPA's OPENJPA_SEQUENCE_TABLE through a Hibernate @TableGenerator (pooled-lo). "
                    "On PostgreSQL the ID column is SMALLINT while Hibernate binds pkColumnValue as a string: add `stringtype=unspecified` "
                    "to the JDBC URL or change the column type. Verify the next id against a copy of production.")
    return changes, todo


# ---- JPQL '?' parameters ------------------------------------------------------
def _number_qmarks(literal_body: str, counter: list) -> str:
    """JDBC-style ? -> ?1, ?2, ... outside string literals and Spring Data expressions (:#{...}, ?#{...}, whose SpEL
    may use ?: and ?.)."""
    out, inq, i, n = [], False, 0, len(literal_body)
    while i < n:
        c = literal_body[i]
        if not inq and c in "#$" and literal_body.startswith("{", i + 1):
            j, depth = i + 1, 0
            while j < n:
                depth += (literal_body[j] == "{") - (literal_body[j] == "}")
                if depth == 0:
                    break
                j += 1
            out.append(literal_body[i:j + 1])
            i = j + 1
            continue
        if c == "'":
            inq = not inq
        nxt = literal_body[i + 1] if i + 1 < n else ""
        if c == "?" and not inq and not nxt.isdigit() and nxt != "#":
            counter[0] += 1
            out.append(f"?{counter[0]}")
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _renumber_args(args: str) -> str:
    if re.search(r"\?\d", args):
        return args  # already numbered (or mixed): leave alone
    counter, out, j = [0], [], 0
    while j < len(args):
        if args[j] == '"':
            k = skip_java_literal(args, j)
            lit = args[j:k]
            q = 3 if lit.startswith('"""') else 1
            out.append(lit[:q] + _number_qmarks(lit[q:-q], counter) + lit[-q:])
            j = k
            continue
        out.append(args[j]); j += 1
    return "".join(out)


def cm_jpql_positional(root: Path) -> tuple[list[str], list[str]]:
    changes = []
    for p in walk(root):
        t = read(p)
        if not t or "?" not in t:
            continue
        new = t
        if p.suffix in (".java", ".kt"):
            spans = []
            for m in re.finditer(r"\bcreateQuery\s*\(|@(?:NamedQuery|Query)\s*\(", t):
                k = t.index("(", m.start())
                e = balanced(t, k)
                if e == -1:
                    continue
                args = t[k + 1:e]
                if m.group(0).startswith("@Query") and re.search(r"nativeQuery\s*=\s*true", args):
                    continue
                if m.group(0).startswith("@NamedQuery"):
                    q = ann_attr(args, "query")
                    if q is None:
                        continue
                spans.append((k + 1, e))
            for a, b in sorted(spans, reverse=True):
                new = new[:a] + _renumber_args(new[a:b]) + new[b:]
        elif p.name == "orm.xml" or (p.suffix == ".xml" and "<named-query" in t):
            new = re.sub(r"(<named-query\b[^>]*>\s*<query>)(.*?)(</query>)",
                         lambda m: m.group(1) + (_number_qmarks(m.group(2), [0]) if not re.search(r"\?\d", m.group(2)) else m.group(2)) + m.group(3),
                         new, flags=re.S)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: JDBC-style '?' JPQL parameters numbered (?1, ?2, ...)")
    return changes, []


# ---- Netflix OSS --------------------------------------------------------------
HYSTRIX_PROP_MAP = {
    "circuitBreaker.requestVolumeThreshold": ("circuitbreaker", "minimum-number-of-calls", ""),
    "circuitBreaker.errorThresholdPercentage": ("circuitbreaker", "failure-rate-threshold", ""),
    "circuitBreaker.sleepWindowInMilliseconds": ("circuitbreaker", "wait-duration-in-open-state", "ms"),
    "metrics.rollingStats.timeInMilliseconds": ("circuitbreaker", "sliding-window-size", "s"),
    "execution.isolation.thread.timeoutInMilliseconds": ("timelimiter", "timeout-duration", "ms"),
}


def _r4j_props(scope: str, name: str, prop: str, value: str):
    """-> list of (key, value) or None if unmapped. scope: 'instances' or 'configs'."""
    m = HYSTRIX_PROP_MAP.get(prop)
    if not m:
        return None
    kind, key, unit = m
    base = f"resilience4j.{kind}.{scope}.{name}"
    if unit == "ms":
        return [(f"{base}.{key}", f"{value}ms")]
    if unit == "s":
        try:
            secs = max(1, int(value) // 1000)
        except ValueError:
            return None
        return [(f"{base}.sliding-window-type", "TIME_BASED"), (f"{base}.{key}", str(secs))]
    return [(f"{base}.{key}", value)]


def _method_name_after(text: str, pos: int) -> str | None:
    for m in re.finditer(r"(@)?\b([A-Za-z_]\w*)\s*\(", text[pos:pos + 2000]):
        if m.group(1):
            k = pos + m.end() - 1
            e = balanced(text, k)
            continue
        if m.group(2) in ("if", "for", "while", "switch", "catch", "synchronized", "return", "new"):
            continue
        return m.group(2)
    return None


def _add_throwable_param(text: str, method: str) -> str:
    for m in re.finditer(r"(?<![.\w\"])(?:[\w<>\[\],.?]+\s+)" + re.escape(method) + r"\s*\(", text):
        k = m.end() - 1
        e = balanced(text, k)
        if e == -1:
            continue
        after = text[e + 1:e + 200].lstrip()
        if not (after.startswith("{") or after.startswith("throws")):
            continue  # a call, not a declaration
        params = text[k + 1:e]
        if re.search(r"\b(Throwable|Exception|\w+Exception)\s+\w+\s*$", params.strip()):
            return text
        new_params = (params.rstrip() + ", Throwable throwable") if params.strip() else "Throwable throwable"
        return text[:k + 1] + new_params + text[e:]
    return text


# HystrixCommand API a converted subclass cannot keep (no Resilience4j counterpart on the command object)
HYSTRIX_COMMAND_ONLY = r"getExecutionException|getFailedExecutionException|isResponseTimedOut|isCircuitBreakerOpen|isResponseFromFallback|" \
                       r"isSuccessfulExecution|isFailedExecution|getExecutionEvents|getMetrics|getProperties|getCommandKey|getCommandGroup"


# HystrixCommandProperties.Setter() -> CircuitBreakerConfig.Builder; defaults are Hystrix's
HYSTRIX_SETTER_CB = {
    "withCircuitBreakerRequestVolumeThreshold": "minimumNumberOfCalls",
    "withCircuitBreakerErrorThresholdPercentage": "failureRateThreshold",
    "withCircuitBreakerSleepWindowInMilliseconds": "waitDurationInOpenState",
    "withMetricsRollingStatisticalWindowInMilliseconds": "slidingWindowSize",
}
HYSTRIX_CB_DEFAULTS = {"slidingWindowSize": "10", "minimumNumberOfCalls": "20", "failureRateThreshold": "50",
                       "waitDurationInOpenState": "Duration.ofSeconds(5)"}
# Setter() options for what Resilience4j does not have (isolation, request log/cache, metrics buckets): dropped
HYSTRIX_SETTER_DROPPED = re.compile(r"withExecutionIsolation(?:Strategy|ThreadInterruptOn\w+|SemaphoreMaxConcurrentRequests)|"
                                    r"withFallbackIsolationSemaphoreMaxConcurrentRequests|withRequest(?:Cache|Log)Enabled|withMetrics\w+")
HYSTRIX_COMMAND_RX = re.compile(r"\b(class\s+(\w+)(?:\s*<[^>{]*>)?)\s+extends\s+(?:com\.netflix\.hystrix\.)?HystrixCommand\s*<")


def _hystrix_cb_value(builder: str, value: str) -> str:
    lit = value.strip().rstrip("Ll").replace("_", "")
    if builder == "waitDurationInOpenState":
        if lit.isdigit():
            return f"Duration.ofSeconds({int(lit) // 1000})" if int(lit) % 1000 == 0 else f"Duration.ofMillis({int(lit)})"
        return f"Duration.ofMillis({value.strip()})"
    if builder == "slidingWindowSize":
        return str(max(1, int(lit) // 1000)) if lit.isdigit() else f"Math.max(1, {value.strip()} / 1000)"
    return value.strip()


def _hystrix_command_class(t: str, start: int = 0, extended: frozenset = frozenset(), queue_used: bool = True):
    """class X extends HystrixCommand<T> -> a plain class whose execute() (and queue(), when the project calls it) runs run()
    through a Resilience4j CircuitBreaker configured like Hystrix: per command key, Hystrix's defaults (20 calls in 10 s,
    50 % failures, open for 5 s) or the Setter().withCircuitBreaker*() values the command set.
    Returns (new text or None, note, position to search on from (-1: no command left), todos)."""
    m = HYSTRIX_COMMAND_RX.search(t, start)
    if not m:
        return None, "", -1, []
    k = m.end() - 1
    e = balanced(t, k, "<", ">")
    rtype = t[k + 1:e].strip()
    cls = m.group(2)
    body_open = t.index("{", e)
    body_close = balanced(t, body_open, "{", "}")
    body = t[body_open + 1:body_close]
    if re.search(r"\b(?:" + HYSTRIX_COMMAND_ONLY + r")\s*\(", body) or re.search(r"\b(?:observe|toObservable|resumeWithFallback)\s*\(", body):
        return None, f"{cls} uses HystrixCommand API beyond run()/getFallback()", m.end(), []
    mask = java_code_mask(t)
    decl_start = max(mask.rfind(c, 0, m.start()) for c in ";{}") + 1
    abstract = re.search(r"\babstract\b", mask[decl_start:m.start()]) is not None
    key, cfg, todos, dropped, edits = None, dict(HYSTRIX_CB_DEFAULTS), [], [], set()
    for s in re.finditer(r"\bsuper\s*\(", body):
        se = balanced(body, s.end() - 1)
        args = body[s.end():se]
        im = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*", args)
        field = im and re.search(r"^[ \t]*(?:(?:private|protected|public|static|final)\s+)*(?:HystrixCommand\.)?Setter\s+"
                                 + im.group(1) + r"\s*=", body, re.M)
        if field:  # super(SETTER): read the command's Setter field, then drop it
            fe = _statement_end(java_code_mask(body), field.start(), len(body))
            args = body[field.end():fe - 1]
            edits.add((field.start(), fe))
        elif not re.search(r"Hystrix|Setter", args):
            return None, f"{cls}: super(...) without Hystrix keys", m.end(), []
        km = re.search(r"HystrixCommandKey\.Factory\.asKey\s*\(\s*(\"[^\"]+\"|[^)]*)\)", args)
        if km and km.group(1).startswith('"'):
            key = km.group(1)[1:-1]
        elif km:
            todos.append(f"{cls}: the command key is computed ({km.group(1).strip()}) - the class has one circuit breaker now; "
                         "key a CircuitBreakerRegistry by it if the keys must stay apart")
        top = split_top_level(args)
        if len(top) > 1 and not re.search(r"Hystrix|Setter", top[-1]):
            todos.append(f"{cls}: the Hystrix execution timeout ({top[-1]} ms) is gone - Resilience4j does not time out synchronous calls")
        pm = re.search(r"\.andCommandPropertiesDefaults\s*\(", args)
        if pm:
            pe = balanced(args, pm.end() - 1)
            for wm in re.finditer(r"\.(with\w+)\s*\(", args[pm.end():pe]):
                ws = pm.end() + wm.end() - 1
                name, value = wm.group(1), args[ws + 1:balanced(args, ws)].strip()
                if name in HYSTRIX_SETTER_CB:
                    cfg[HYSTRIX_SETTER_CB[name]] = _hystrix_cb_value(HYSTRIX_SETTER_CB[name], value)
                elif HYSTRIX_SETTER_DROPPED.fullmatch(name):
                    dropped.append(name)
                elif "Timeout" in name:
                    todos.append(f"{cls}: {name}({value}) is gone - Resilience4j does not time out synchronous calls")
                else:
                    todos.append(f"{cls}: Hystrix setting {name}({value}) has no counterpart in the generated circuit breaker")
        edits.add((s.start(), body.index(";", se) + 1))
    for a_, b_ in sorted(edits, reverse=True):  # whole lines when the statement is alone on them
        ls = body.rfind("\n", 0, a_) + 1
        le = body.find("\n", b_)
        le = len(body) if le == -1 else le
        body = body[:ls] + body[le + 1:] if not body[ls:a_].strip() and not body[b_:le].strip() else body[:a_] + body[b_:]
    decl = (r"(?:protected|public)\s+(?:(?:abstract|final|synchronized|static|native|strictfp)\s+)*(?:<[^;{{}}()]*>\s*)?"
            r"[\w$.]+(?:\s*<[^;{{}}()=]*>)?(?:\s*\[\s*\])*\s+{}\s*\(\s*\)")
    has_fb = re.search(decl.format("getFallback"), body) is not None
    has_run = re.search(decl.format("run"), body) is not None
    general = abstract or cls in extended  # subclasses may override run()/getFallback()
    body = re.sub(r"@Override\s+((?:protected|public)\s+(?:(?:abstract|final|synchronized|static|native|strictfp)\s+)*"
                  r"(?:<[^;{}()]*>\s*)?[\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*\s+(?:run|getFallback|getCacheKey)\s*\(\s*\))",
                  r"\1", body)
    ind = (re.search(r"\n([ \t]+)\S", body) or [None, "    "])[1]
    cb_t = "CircuitBreaker" if "circuitbreaker.annotation.CircuitBreaker" not in t else "io.github.resilience4j.circuitbreaker.CircuitBreaker"
    builder = [f".slidingWindowType(CircuitBreakerConfig.SlidingWindowType.TIME_BASED).slidingWindowSize({cfg['slidingWindowSize']})",
               f".minimumNumberOfCalls({cfg['minimumNumberOfCalls']}).failureRateThreshold({cfg['failureRateThreshold']})",
               f".waitDurationInOpenState({cfg['waitDurationInOpenState']}).build());"]
    custom = cfg != HYSTRIX_CB_DEFAULTS
    how = "the command's Hystrix settings" if custom else "Hystrix's defaults"
    if key or not general:
        key = key or cls
        gen = [f"/** Hystrix command \"{key}\": one circuit breaker for all instances, {how} (spring-migrate). */",
               f"private static final {cb_t} CIRCUIT_BREAKER = {cb_t}.of(\"{key}\", CircuitBreakerConfig.custom()"]
        call = "CIRCUIT_BREAKER.executeCallable(this::run)"
    else:  # Hystrix keyed commands by class name (getClass().getSimpleName()): one breaker per subclass
        gen = [f"/** Hystrix commands: one circuit breaker per command class, {how} (spring-migrate). */",
               "private static final CircuitBreakerRegistry CIRCUIT_BREAKERS = CircuitBreakerRegistry.of(CircuitBreakerConfig.custom()"]
        call = "CIRCUIT_BREAKERS.circuitBreaker(getClass().getSimpleName()).executeCallable(this::run)"
    gen += ["        " + x for x in builder] + [""]
    if general and not has_run and abstract:
        gen += ["/** Was HystrixCommand.run(). */", f"protected abstract {rtype} run() throws Exception;", ""]
    if general and not has_fb:
        gen += ["/** Was HystrixCommand.getFallback(): override it to return a value when run() fails or the circuit is open. */",
                f"protected {rtype} getFallback() {{",
                "    throw new UnsupportedOperationException(\"No fallback available.\");", "}", ""]
    gen += ["/** Was HystrixCommand.execute(): run() through the circuit breaker" +
            (", getFallback() when it fails or the circuit is open. */" if has_fb or general else ". */"),
            f"public {rtype} execute() {{", "    try {", f"        return {call};"]
    if has_fb:
        gen += ["    } catch (Exception e) {", "        return getFallback();", "    }"]
    elif general:
        gen += ["    } catch (Exception e) {", "        try {", "            return getFallback();",
                "        } catch (UnsupportedOperationException noFallback) {",
                "            if (e instanceof RuntimeException) {", "                throw (RuntimeException) e;", "            }",
                "            throw new IllegalStateException(e);", "        }", "    }"]
    else:
        gen += ["    } catch (RuntimeException e) {", "        throw e;", "    } catch (Exception e) {",
                "        throw new IllegalStateException(e);", "    }"]
    gen += ["}"]
    if queue_used:
        gen += ["", "/** Was HystrixCommand.queue(): execute() on a pool of 10 threads, like Hystrix's default thread pool. */",
                f"public Future<{rtype}> queue() {{", "    return CompletableFuture.supplyAsync(this::execute, QUEUE);", "}", "",
                "private static final ExecutorService QUEUE = Executors.newFixedThreadPool(10, runnable -> {",
                f"    Thread thread = new Thread(runnable, \"{key or cls}-queue\");", "    thread.setDaemon(true);",
                "    return thread;", "});"]
    body = body.rstrip() + "\n\n" + "\n".join((ind + x) if x else "" for x in gen) + "\n"
    head = m.group(1) + t[e + 1:body_open].rstrip() + " {"
    new = t[:m.start()] + head + body + t[body_close:]
    imps = ["io.github.resilience4j.circuitbreaker.CircuitBreakerConfig", "java.time.Duration"]
    imps += ["io.github.resilience4j.circuitbreaker.CircuitBreaker"] if "CIRCUIT_BREAKER =" in body and cb_t == "CircuitBreaker" else []
    imps += ["io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry"] if "CIRCUIT_BREAKERS =" in body else []
    imps += ["java.util.concurrent.CompletableFuture", "java.util.concurrent.ExecutorService", "java.util.concurrent.Executors",
             "java.util.concurrent.Future"] if queue_used else []
    for imp in imps:
        new = add_import(new, imp)
    if dropped:
        todos.append(f"{cls}: dropped Hystrix settings without counterpart ({', '.join(sorted(set(dropped)))}) - "
                     "Resilience4j runs the call on the caller's thread")
    # search on after the converted class (everything behind it is unchanged)
    return new, f"{cls} -> Resilience4j circuit breaker \"{key or cls + ' (per class)'}\" ({how})", len(new) - (len(t) - body_close), todos


def _drop_hystrix_request_context(t: str) -> str:
    """HystrixRequestContext only served Hystrix request caching/collapsing: drop its set-up and shutdown."""
    m = re.search(r"(?:final\s+)?HystrixRequestContext\s+(\w+)\s*=\s*HystrixRequestContext\.initializeContext\s*\(\s*\)\s*;[ \t]*\n?", t)
    if not m:
        return re.sub(r"[ \t]*HystrixRequestContext\.initializeContext\s*\(\s*\)\s*;[ \t]*\n?", "", t)
    var = m.group(1)
    t = t[:m.start()] + t[m.end():]
    t = re.sub(r"[ \t]*(?:if\s*\(\s*" + var + r"\s*!=\s*null\s*\)\s*)?" + var + r"\s*\.\s*shutdown\s*\(\s*\)\s*;[ \t]*\n?", "", t)
    # try { X } finally { } -> X
    for fm in reversed(list(re.finditer(r"\btry\s*\{", t))):
        te = balanced(t, fm.end() - 1, "{", "}")
        rest = re.match(r"\s*finally\s*\{\s*\}", t[te + 1:])
        if rest:
            inner = t[fm.end():te]
            lines = inner.strip("\n").split("\n")
            dedent = [ln[4:] if ln.startswith("    ") else ln for ln in lines]
            line_start = t.rfind("\n", 0, fm.start()) + 1
            t = t[:line_start] + "\n".join(dedent).rstrip() + t[te + 1 + rest.end():]
    return re.sub(r"(\bcatch\s*\([^)]*\)\s*\{[^{}]*\})\s*finally\s*\{\s*\}", r"\1", t)  # try { } catch { } finally { }


def cm_hystrix(root: Path) -> tuple[list[str], list[str]]:
    changes, todo, props, mods = [], [], [], set()
    sources = {p: read(p) or "" for p in java_sources(root)}
    commands = {m.group(2) for t in sources.values() if "HystrixCommand" in t for m in HYSTRIX_COMMAND_RX.finditer(t)}
    extended = frozenset(c for c in commands if any(re.search(r"\bextends\s+(?:[\w.]+\.)?" + c + r"\b", t) for t in sources.values()))
    queue_used = bool(commands) and any(re.search(r"\.queue\s*\(\s*\)", t) for t in sources.values())
    converted = set()
    for p, t in sources.items():
        if "Hystrix" not in t and "EnableCircuitBreaker" not in t:
            continue
        new = t
        for ann in ("EnableHystrix", "EnableCircuitBreaker", "EnableHystrixDashboard"):
            new, _ = remove_annotation(new, ann)
        for s, e, args in sorted(annotation_spans(new, "HystrixCommand"), reverse=True):
            method = _method_name_after(new, e)
            name = unquote_java(ann_attr(args, "commandKey")) or method or "default"
            fb = unquote_java(ann_attr(args, "fallbackMethod"))
            for pm in re.finditer(r"@HystrixProperty\s*\(\s*name\s*=\s*\"([^\"]+)\"\s*,\s*value\s*=\s*\"([^\"]*)\"\s*\)", args or ""):
                mapped = _r4j_props("instances", name, pm.group(1), pm.group(2))
                if mapped:
                    props += [(k, v, module_of(p, root)) for k, v in mapped]
                else:
                    todo.append(f"{rel(p, root)}: Hystrix property {pm.group(1)}={pm.group(2)} on {method}() has no Resilience4j equivalent")
            ign = ann_attr(args, "ignoreExceptions")
            if ign:
                for i, c in enumerate(re.findall(r"([\w.]+)\.class", ign)):
                    fq = c if "." in c else next((x for x in java_imports(new) if x.endswith("." + c)), None)
                    if not fq and c in ("RuntimeException", "IllegalArgumentException", "IllegalStateException", "Exception"):
                        fq = "java.lang." + c
                    if not fq:
                        pkgm = re.search(r"^\s*package\s+([\w.]+)\s*;", new, re.M)
                        fq = f"{pkgm.group(1)}.{c}" if pkgm else c
                    props.append((f"resilience4j.circuitbreaker.instances.{name}.ignore-exceptions[{i}]", fq, module_of(p, root)))
            rep = f'@CircuitBreaker(name = "{name}"' + (f', fallbackMethod = "{fb}"' if fb else "") + ")"
            new = new[:s] + rep + new[e:]
            if fb:
                new = _add_throwable_param(new, fb)
            new = add_import(new, "io.github.resilience4j.circuitbreaker.annotation.CircuitBreaker")
        pos, manual = 0, False
        while pos >= 0:
            cmd, note, pos, cmd_todo = _hystrix_command_class(new, pos, extended, queue_used)
            if cmd:
                new = cmd
                converted.add(note.split()[0])
                changes.append(f"{rel(p, root)}: HystrixCommand subclass {note}")
                todo += [f"{rel(p, root)}: {x}" for x in cmd_todo]
                km = re.search(r'circuit breaker "([^" ]+)"', note)
                if km and any(ConfigFile(f).keys_matching(r"hystrix\.command\." + re.escape(km.group(1)) + r"\.") for f in config_files(root)):
                    todo.append(f"{rel(p, root)}: hystrix.command.{km.group(1)}.* is configured - the circuit breaker of that command "
                                "is built in code now: put the values into its CircuitBreakerConfig")
            elif note:
                manual = True
                todo.append(f"{rel(p, root)}: {note} - rewrite it with CircuitBreakerFactory/CircuitBreaker by hand")
        if "HystrixRequestContext" in new and not re.search(r"HystrixRequestCache|@CacheResult|HystrixCollapser|@HystrixCollapser", new):
            new = _drop_hystrix_request_context(new)
        # javanica request caching: Resilience4j has none - every call goes to the method (same results, more calls)
        for ann in ("CacheResult", "CacheRemove", "CacheKey"):
            new, n = remove_annotation(new, ann)
            if n:
                changes.append(f"{rel(p, root)}: @{ann} removed (Hystrix request cache; no Resilience4j counterpart)")
        new = remove_import(new, r"com\.netflix\.hystrix\.[\w.]+|org\.springframework\.cloud\.netflix\.hystrix\.[\w.]+|"
                                 r"org\.springframework\.cloud\.client\.circuitbreaker\.EnableCircuitBreaker")
        if write_if_changed(p, t, new):
            mods.add(module_of(p, root))
            changes.append(f"{rel(p, root)}: Hystrix -> Resilience4j (@CircuitBreaker, fallback signature)")
        code = re.sub(r"^\s*import\s.*$", "", java_code_mask(new), flags=re.M)
        if re.search(r"\bHystrix\w*\b", code) and not manual:
            todo.append(f"{rel(p, root)}: still references Hystrix API ({', '.join(sorted(set(re.findall(r'Hystrix\w*', code))))}) - "
                        f"rewrite with CircuitBreakerFactory")
    if converted:  # callers of converted commands: observe()/toObservable() (RxJava) have no counterpart
        names = "|".join(map(re.escape, sorted(converted)))
        for p, t in sources.items():
            if re.search(r"\b(?:" + names + r")\b", t) and re.search(r"\.(?:observe|toObservable)\s*\(\s*\)", t):
                todo.append(f"{rel(p, root)}: calls observe()/toObservable() on a converted Hystrix command - use execute() or queue()")
    # configuration files: hystrix.command.<key>.<prop>
    for f in config_files(root):
        c = ConfigFile(f)
        hit = False
        for e in c.keys_matching(r"hystrix\."):
            m = re.match(r"hystrix\.command\.([\w-]+)\.(.+)$", e["key"])
            mapped = None
            if m:
                scope = "configs" if m.group(1) == "default" else "instances"
                mapped = _r4j_props(scope, m.group(1), m.group(2), e["value"])
            doc = c.remove(e["key"])
            hit = True
            if mapped:
                for k, v in mapped:
                    c.put(k, v, doc=doc or 0)
            else:
                todo.append(f"{rel(f, root)}: dropped Hystrix setting {e['key']}={e['value']} (no Resilience4j equivalent)")
        for e in c.keys_matching(r"feign\.hystrix\.enabled$"):
            doc = c.remove(e["key"]); hit = True
            c.put("spring.cloud.openfeign.circuitbreaker.enabled", e["value"], doc=doc or 0)
        if hit and c.save():
            mods.add(module_of(f, root))
            changes.append(f"{rel(f, root)}: Hystrix settings -> resilience4j.*")
    if props:
        by_mod: dict[Path, list] = {}
        for k, v, m in props:
            by_mod.setdefault(m, []).append((k, v))
        for m, kv in by_mod.items():
            c = main_config(root, m)
            for k, v in kv:
                if c.get(k) is None:
                    c.put(k, v)
            if c.save():
                changes.append(f"{rel(c.path, root)}: @HystrixProperty settings -> resilience4j.*")
    # build files
    for bf in list(build_files(root)):
        t = read(bf) or ""
        new, removed = build_remove_deps(bf, t, lambda g, a: "hystrix" in (a or "").lower() or (g or "") == "com.netflix.hystrix")
        if not removed and write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: removed Hystrix from <dependencyManagement>")
            continue
        if removed or (module_of(bf, root) in mods and changes):
            new = build_add_dep(bf, new, "org.springframework.cloud", "spring-cloud-starter-circuitbreaker-resilience4j")
            new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-aop")
            inherited = reactor_text(root, bf)
            if bf.name == "pom.xml" and not re.search(r"spring-cloud-dependencies|spring-cloud-starter-parent", new + inherited):
                top = reactor_ancestors(root, bf)[-1]
                if top == bf:
                    new = pom_set_property(new, "spring-cloud.version", cloud_version_for("3.5"))
                    new = pom_ensure_bom(new, "org.springframework.cloud", "spring-cloud-dependencies", "${spring-cloud.version}")
                else:
                    tt = read(top) or ""
                    tt2 = pom_ensure_bom(pom_set_property(tt, "spring-cloud.version", cloud_version_for("3.5")),
                                         "org.springframework.cloud", "spring-cloud-dependencies", "${spring-cloud.version}")
                    if write_if_changed(top, tt, tt2):
                        changes.append(f"{rel(top, root)}: added the Spring Cloud BOM (inherited by {rel(bf, root)})")
            if write_if_changed(bf, t, new):
                changes.append(f"{rel(bf, root)}: {', '.join(removed) or 'Hystrix'} -> spring-cloud-starter-circuitbreaker-resilience4j + spring-boot-starter-aop")
    if changes:
        todo.append("Hystrix -> Resilience4j: Resilience4j does not time out synchronous calls (Hystrix did, default 1s) and runs on the caller "
                    "thread (no thread-pool isolation). Add @TimeLimiter/@Bulkhead where you relied on that.")
    return changes, todo


def _ribbon_rule_bean(method: str, kind: str) -> str:
    cls = "RandomLoadBalancer" if kind == "Random" else "RoundRobinLoadBalancer"
    return (f"@Bean\n    public ReactorLoadBalancer<ServiceInstance> {method}(Environment environment, LoadBalancerClientFactory factory) {{\n"
            f"        String name = environment.getProperty(LoadBalancerClientFactory.PROPERTY_NAME);\n"
            f"        return new {cls}(factory.getLazyProvider(name, ServiceInstanceListSupplier.class), name);\n    }}")


# Ribbon retry settings (per client or global) -> spring.cloud.loadbalancer[.clients.<name>].retry.*
RIBBON_RETRY = {"maxautoretries": "max-retries-on-same-service-instance", "maxautoretriesnextserver": "max-retries-on-next-service-instance",
                "oktoretryonalloperations": "retry-on-all-operations", "retryablestatuscodes": "retryable-status-codes"}


def cm_ribbon(root: Path) -> tuple[list[str], list[str]]:
    changes, todo, mods = [], [], set()
    for p in java_sources(root):
        t = read(p) or ""
        if "Ribbon" not in t and "netflix.loadbalancer" not in t:
            continue
        new = t
        new = re.sub(r"@(?:[\w.]+\.)?RibbonClients\b", "@LoadBalancerClients", new)
        new = re.sub(r"@(?:[\w.]+\.)?RibbonClient\b", "@LoadBalancerClient", new)
        if "@LoadBalancerClient" in new:
            new = add_import(new, "org.springframework.cloud.loadbalancer.annotation.LoadBalancerClient")
            if "@LoadBalancerClients" in new:
                new = add_import(new, "org.springframework.cloud.loadbalancer.annotation.LoadBalancerClients")
        # IRule beans with a direct LoadBalancer equivalent
        rx = re.compile(r"@Bean\s+(?:public\s+|protected\s+)?IRule\s+(\w+)\s*\(\s*\)\s*\{\s*return\s+new\s+(Random|RoundRobin)Rule\s*\(\s*\)\s*;\s*\}")
        if rx.search(new):
            new = rx.sub(lambda m: _ribbon_rule_bean(m.group(1), m.group(2)), new)
            for imp in ("org.springframework.cloud.client.ServiceInstance", "org.springframework.cloud.loadbalancer.core.ReactorLoadBalancer",
                        "org.springframework.cloud.loadbalancer.core.RandomLoadBalancer", "org.springframework.cloud.loadbalancer.core.RoundRobinLoadBalancer",
                        "org.springframework.cloud.loadbalancer.core.ServiceInstanceListSupplier",
                        "org.springframework.cloud.loadbalancer.support.LoadBalancerClientFactory", "org.springframework.core.env.Environment"):
                new = add_import(new, imp)
            new = drop_unused_imports(new, ["org.springframework.cloud.loadbalancer.core.RandomLoadBalancer",
                                            "org.springframework.cloud.loadbalancer.core.RoundRobinLoadBalancer"])
        new = remove_import(new, r"org\.springframework\.cloud\.netflix\.ribbon\.[\w.]+|com\.netflix\.loadbalancer\.(?:Random|RoundRobin)Rule|com\.netflix\.loadbalancer\.IRule")
        if write_if_changed(p, t, new):
            mods.add(module_of(p, root))
            changes.append(f"{rel(p, root)}: Ribbon -> Spring Cloud LoadBalancer")
        if re.search(r"\b(IRule|IPing|ServerList|ILoadBalancer|com\.netflix\.loadbalancer)\b", re.sub(r"^\s*import.*$", "", new, flags=re.M)):
            todo.append(f"{rel(p, root)}: custom Ribbon IRule/IPing/ServerList - implement ReactorServiceInstanceLoadBalancer / ServiceInstanceListSupplier")
    builds = "".join(read(bf) or "" for bf in build_files(root))
    feign = "openfeign" in builds or any("@FeignClient" in (read(p) or "") for p in java_sources(root, main_only=True))
    gateway = re.search(r"zuul|gateway-server-webmvc|gateway-mvc", builds) is not None
    annotated = {m.group(1) for p in java_sources(root, main_only=True)
                 for m in re.finditer(r"@LoadBalancerClient\s*\(\s*(?:name\s*=\s*|value\s*=\s*)?\"([^\"]+)\"", read(p) or "")}
    random_rule: dict[Path, set] = {}
    for f in config_files(root):
        c = ConfigFile(f)
        hit, mapped, dropped = False, [], []
        entries = c.keys_matching(r"(?:[\w-]+\.)?ribbon\.|spring\.cloud\.loadbalancer\.ribbon\.")
        secure = {m.group(1) for e in entries if (m := re.match(r"([\w-]+)\.ribbon\.IsSecure$", e["key"])) and e["value"].strip() == "true"}
        eager = any(re.match(r"ribbon\.eager-?load\.enabled$", e["key"], re.I) and e["value"].strip() == "true" for e in entries)
        for e in entries:
            doc = c.remove(e["key"]); hit = True
            m = re.match(r"(?:([\w-]+)\.)?ribbon\.(.+)$", e["key"])
            client, prop = (m.group(1), m.group(2)) if m and not e["key"].startswith("spring.cloud.") else (None, "enabled")
            np_, v = prop.replace("-", "").lower(), e["value"].strip()
            lb = f"spring.cloud.loadbalancer.clients.{client}" if client else "spring.cloud.loadbalancer"
            put = []
            if np_ == "listofservers" and client:
                for i, srv in enumerate(x.strip() for x in v.split(",") if x.strip()):
                    put.append((f"spring.cloud.discovery.client.simple.instances.{client}[{i}].uri",
                                srv if "://" in srv else ("https://" if client in secure else "http://") + srv))
            elif np_ in RIBBON_RETRY:
                put.append((f"{lb}.retry.{RIBBON_RETRY[np_]}", v))
            elif np_ in ("connecttimeout", "readtimeout") and feign:
                put.append((f"spring.cloud.openfeign.client.config.{client or 'default'}.{'connect' if np_ == 'connecttimeout' else 'read'}-timeout", v))
            elif np_ in ("connecttimeout", "readtimeout") and gateway and not client:
                put.append((f"spring.cloud.gateway.server.webmvc.http-client.{'connect' if np_ == 'connecttimeout' else 'read'}-timeout", v + "ms"))
            elif np_ in ("maxtotalhttpconnections", "maxtotalconnections") and feign and not client:
                put.append(("spring.cloud.openfeign.httpclient.max-connections", v))
            elif np_ in ("maxhttpconnectionsperhost", "maxconnectionsperhost") and feign and not client:
                put.append(("spring.cloud.openfeign.httpclient.max-connections-per-route", v))
            elif np_ == "serverlistrefreshinterval":
                put.append(("spring.cloud.loadbalancer.cache.ttl", v + "ms"))
            elif np_ == "eagerload.clients" and eager:
                put.append(("spring.cloud.loadbalancer.eager-load.clients", v))
            elif np_ == "nfloadbalancerruleclassname":
                rule = v.rsplit(".", 1)[-1]
                if rule == "RandomRule" and (client or "<default>") not in annotated:
                    random_rule.setdefault(module_of(f, root), set()).add(client)
                    mapped.append(e["key"])
                elif not v.startswith("com.netflix.loadbalancer."):
                    todo.append(f"{rel(f, root)}: {e['key']}={v} - custom Ribbon rule: implement it as a ReactorServiceInstanceLoadBalancer "
                                f"and register it with @LoadBalancerClient(name = \"{client or '...'}\", configuration = ...)")
                else:
                    dropped.append(f"{e['key']} ({rule} -> round robin)")
            elif np_ in ("niwsserverlistclassname", "nfloadbalancerpingclassname") and not v.startswith("com.netflix."):
                todo.append(f"{rel(f, root)}: {e['key']}={v} - custom Ribbon {'server list' if 'server' in np_ else 'ping'}: implement a "
                            f"ServiceInstanceListSupplier (or use spring.cloud.loadbalancer.configurations=health-check)")
            elif np_ not in ("eureka.enabled", "enabled", "issecure", "eagerload.enabled"):
                dropped.append(e["key"])
            for k, val in put:
                c.put(k, val, doc=doc or 0)
                mapped.append(e["key"])
        if hit and c.save():
            mods.add(module_of(f, root))
            changes.append(f"{rel(f, root)}: Ribbon settings -> Spring Cloud LoadBalancer"
                           + (f" ({len(set(mapped))} mapped)" if mapped else "")
                           + (f"; removed (Ribbon-only, nothing reads them now): {', '.join(dropped)}" if dropped else ""))
    for mod, clients in random_rule.items():
        pkg, src_dir = main_package(mod)
        if not pkg:
            todo.append(f"{rel(mod, root)}: RandomRule for {', '.join(sorted(c or 'all clients' for c in clients))} - "
                        f"register a RandomLoadBalancer with @LoadBalancerClient (no @SpringBootApplication found)")
            continue
        named = sorted(c for c in clients if c)
        args = []
        if named:
            args.append("value = {" + ", ".join(f'@LoadBalancerClient(name = "{c}", configuration = RandomLoadBalancerConfiguration.class)'
                                                for c in named) + "}")
        if None in clients:
            args.append("defaultConfiguration = RandomLoadBalancerConfiguration.class")
        java = "\n".join(x for x in [
            f"package {pkg};", "",
            "import org.springframework.cloud.client.ServiceInstance;",
            "import org.springframework.cloud.loadbalancer.annotation.LoadBalancerClient;" if named else None,
            "import org.springframework.cloud.loadbalancer.annotation.LoadBalancerClients;",
            "import org.springframework.cloud.loadbalancer.core.RandomLoadBalancer;",
            "import org.springframework.cloud.loadbalancer.core.ReactorLoadBalancer;",
            "import org.springframework.cloud.loadbalancer.core.ServiceInstanceListSupplier;",
            "import org.springframework.cloud.loadbalancer.support.LoadBalancerClientFactory;",
            "import org.springframework.context.annotation.Bean;",
            "import org.springframework.context.annotation.Configuration;",
            "import org.springframework.core.env.Environment;", "",
            "/** Was ribbon.NFLoadBalancerRuleClassName=com.netflix.loadbalancer.RandomRule (spring-migrate). */",
            "@Configuration(proxyBeanMethods = false)",
            "@LoadBalancerClients(" + ", ".join(args) + ")",
            "public class LoadBalancerRulesConfiguration {",
            "}", "",
            "/** Not a @Configuration on purpose: it is only used through @LoadBalancerClients, in each client's own context. */",
            "class RandomLoadBalancerConfiguration {", "",
            "    @Bean",
            "    ReactorLoadBalancer<ServiceInstance> randomLoadBalancer(Environment environment, LoadBalancerClientFactory factory) {",
            "        String name = environment.getProperty(LoadBalancerClientFactory.PROPERTY_NAME);",
            "        return new RandomLoadBalancer(factory.getLazyProvider(name, ServiceInstanceListSupplier.class), name);",
            "    }",
            "}", ""] if x is not None)
        target = src_dir / "LoadBalancerRulesConfiguration.java"
        if not target.exists():
            write_file(target, java)
            mods.add(mod)
            changes.append(f"{rel(target, root)}: RandomRule -> RandomLoadBalancer for {', '.join(c or 'all clients' for c in sorted(clients, key=str))}")
    for bf in list(build_files(root)):
        t = read(bf) or ""
        new, removed = build_remove_deps(bf, t, lambda g, a: "ribbon" in (a or "").lower())
        if not removed and write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: removed Ribbon from <dependencyManagement>")
        if removed:
            new = build_add_dep(bf, new, "org.springframework.cloud", "spring-cloud-starter-loadbalancer")
            if write_if_changed(bf, t, new):
                changes.append(f"{rel(bf, root)}: {', '.join(removed)} -> spring-cloud-starter-loadbalancer")
    return changes, todo


def _strip_prefix_count(path: str) -> int:
    segs = [s for s in path.split("/") if s]
    n = 0
    for s in segs:
        if "*" in s or "{" in s:
            break
        n += 1
    return n


def cm_zuul(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    zuul_dep = False
    for bf in list(build_files(root)):
        t = read(bf) or ""
        new, removed = build_remove_deps(bf, t, lambda g, a: "zuul" in (a or "").lower())
        if not removed and write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: removed Zuul from <dependencyManagement>")
        if removed:
            zuul_dep = True
            new = build_add_dep(bf, new, "org.springframework.cloud", "spring-cloud-starter-gateway-server-webmvc",
                                version=latest_patch("org.springframework.cloud", "spring-cloud-starter-gateway-server-webmvc", "4.3", "4.3.0"))
            if write_if_changed(bf, t, new):
                changes.append(f"{rel(bf, root)}: {', '.join(removed)} -> spring-cloud-starter-gateway-server-webmvc (servlet, like Zuul 1)")
    for p in java_sources(root):
        t = read(p) or ""
        if "Zuul" not in t:
            continue
        new = t
        for ann in ("EnableZuulProxy", "EnableZuulServer"):
            new, _ = remove_annotation(new, ann)
        new = remove_import(new, r"org\.springframework\.cloud\.netflix\.zuul\.Enable\w+")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: removed @EnableZuulProxy (Gateway MVC is auto-configured)")
        if re.search(r"\bZuulFilter\b|RequestContext\.getCurrentContext", new):
            todo.append(f"{rel(p, root)}: ZuulFilter - port to a Gateway MVC filter function (HandlerFilterFunction / BeforeFilterFunctions)")
    for f in config_files(root):
        c = ConfigFile(f)
        ent = c.keys_matching(r"zuul\.")
        if not ent:
            continue
        routes: dict[str, dict] = {}
        glob: dict[str, str] = {}
        doc = 0
        for e in ent:
            m = re.match(r"zuul\.routes\.([\w-]+)(?:\.([\w-]+))?$", e["key"])
            if m:
                r = routes.setdefault(m.group(1), {})
                r[(m.group(2) or "path").replace("-", "").lower()] = e["value"]
            else:
                glob[e["key"].replace("-", "").lower()] = e["value"]
            doc = c.remove(e["key"]) or doc
        prefix = glob.get("zuul.prefix", "").rstrip("/")
        global_strip = glob.get("zuul.stripprefix", "true").lower() != "false"
        sensitive = glob.get("zuul.sensitiveheaders")
        preserve_host = glob.get("zuul.addhostheader", "false").strip().lower() == "true"
        base = "spring.cloud.gateway.server.webmvc.routes"
        for i, (rid, r) in enumerate(routes.items()):
            path = prefix + (r.get("path") or f"/{rid}/**")
            uri = r.get("url") or f"lb://{r.get('serviceid') or rid}"
            c.put(f"{base}[{i}].id", rid, doc=doc)
            c.put(f"{base}[{i}].uri", uri, doc=doc)
            c.put(f"{base}[{i}].predicates[0]", f"Path={path}", doc=doc)
            filters = []
            strip = r.get("stripprefix", "true").lower() != "false"
            n = (_strip_prefix_count(r.get("path") or f"/{rid}/**") if strip else 0) + (_strip_prefix_count(prefix) if global_strip and prefix else 0)
            if n:
                filters.append(f"StripPrefix={n}")
            sens = r.get("sensitiveheaders", sensitive)
            hdrs = ["Cookie", "Set-Cookie", "Authorization"] if sens is None else [h.strip() for h in sens.split(",") if h.strip()]
            for h in hdrs:
                filters.append(("RemoveResponseHeader=" if h.lower() == "set-cookie" else "RemoveRequestHeader=") + h)
            if preserve_host:
                filters.append("PreserveHostHeader")
            for j, fl in enumerate(filters):
                c.put(f"{base}[{i}].filters[{j}]", fl, doc=doc)
            if uri.startswith("lb://"):
                for bf in build_files(root):
                    bt = read(bf) or ""
                    if "gateway-server-webmvc" in bt:
                        write_if_changed(bf, bt, build_add_dep(bf, bt, "org.springframework.cloud", "spring-cloud-starter-loadbalancer"))
        http_client = "spring.cloud.gateway.server.webmvc.http-client"
        info = []
        for k, v in glob.items():
            if k in ("zuul.prefix", "zuul.stripprefix", "zuul.sensitiveheaders", "zuul.addhostheader"):
                continue
            if k in ("zuul.host.connecttimeoutmillis", "zuul.host.sockettimeoutmillis"):
                c.put(f"{http_client}.{'connect' if 'connect' in k else 'read'}-timeout", v.strip() + "ms", doc=doc)
            elif re.match(r"zuul\.ignoredpatterns", k) or (k == "zuul.retryable" and v.strip().lower() == "true") or \
                    (k == "zuul.addproxyheaders" and v.strip().lower() == "false"):
                todo.append(f"{rel(f, root)}: Zuul setting {k}={v} - "
                            + ("paths it excluded are proxied now unless a route stops them" if "ignored" in k else
                               "add the Retry filter to the routes that need it" if "retry" in k else
                               "Gateway MVC adds X-Forwarded-* headers; switch the XForwardedRequestHeadersFilter off if they must not be sent"))
            else:
                info.append(k)  # Zuul-only: auto-routing, Hystrix isolation, thread pools, servlet path, connection pool
        if info:
            changes.append(f"{rel(f, root)}: removed Zuul-only settings (nothing reads them now): {', '.join(sorted(info))}")
        if c.save():
            changes.append(f"{rel(f, root)}: {len(routes)} Zuul route(s) -> spring.cloud.gateway.server.webmvc.routes "
                           f"(StripPrefix and Zuul's default sensitive-header stripping kept)")
    if zuul_dep and not any("routes" in c for c in changes):
        todo.append("Zuul auto-routed every discovered service (/<serviceId>/**). Gateway MVC does not: add explicit routes for each service you exposed.")
    return changes, todo


def cm_netflix(root: Path) -> tuple[list[str], list[str]]:
    c1, t1 = cm_hystrix(root)
    c2, t2 = cm_ribbon(root)
    c3, t3 = cm_zuul(root)
    return c1 + c2 + c3, t1 + t2 + t3


# ---- legacy spring-security-oauth2 ------------------------------------------
LEGACY_OAUTH_DEP = lambda g, a: (g or "") in ("org.springframework.security.oauth", "org.springframework.security.oauth.boot") or a == "spring-security-jwt"

JWT_CONVERTER_BEAN = """
    /**
     * Added by spring-migrate: tokens from spring-security-oauth2 carry roles in an "authorities" claim; Spring Security 6
     * only maps "scope". This keeps both so existing hasRole/hasAuthority rules keep working.
     */
    @Bean
    public JwtAuthenticationConverter jwtAuthenticationConverter() {
        JwtGrantedAuthoritiesConverter scopes = new JwtGrantedAuthoritiesConverter();
        JwtGrantedAuthoritiesConverter authorities = new JwtGrantedAuthoritiesConverter();
        authorities.setAuthoritiesClaimName("authorities");
        authorities.setAuthorityPrefix("");
        JwtAuthenticationConverter converter = new JwtAuthenticationConverter();
        converter.setJwtGrantedAuthoritiesConverter(jwt -> {
            Collection<GrantedAuthority> all = new ArrayList<>(scopes.convert(jwt));
            if (jwt.hasClaim("authorities")) {
                all.addAll(authorities.convert(jwt));
            }
            return all;
        });
        return converter;
    }
"""

HMAC_DECODER_BEAN = """
    /** Added by spring-migrate: the legacy resource server verified HMAC-signed JWTs with a shared key. */
    @Bean
    public JwtDecoder jwtDecoder(@Value("${app.legacy-oauth2.jwt.hmac-secret}") String secret) {
        return NimbusJwtDecoder.withSecretKey(new SecretKeySpec(secret.trim().getBytes(StandardCharsets.UTF_8), "HmacSHA256")).build();
    }
"""


def _legacy_rs_mode(root: Path) -> tuple[str, list[str]]:
    """Map security.oauth2.resource.* to spring.security.oauth2.resourceserver.*; returns ('jwt'|'opaque'|'hmac', changes)."""
    changes, mode = [], "jwt"
    for f in config_files(root):
        c = ConfigFile(f)
        ent = {e["key"].replace("-", "").lower(): e for e in c.keys_matching(r"security\.oauth2\.")}
        if not ent:
            continue
        doc = 0
        def take(k):
            nonlocal doc
            e = ent.get(k)
            if e:
                doc = c.remove(e["key"]) or doc
                return e["value"]
            return None
        jwk = take("security.oauth2.resource.jwk.keyseturi")
        keyval = take("security.oauth2.resource.jwt.keyvalue")
        keyuri = take("security.oauth2.resource.jwt.keyuri")
        info = take("security.oauth2.resource.tokeninfouri")
        rid = take("security.oauth2.resource.id") or take("security.oauth2.resource.resourceid")
        cid = take("security.oauth2.client.clientid")
        csec = take("security.oauth2.client.clientsecret")
        tok = take("security.oauth2.client.accesstokenuri")
        auth = take("security.oauth2.client.userauthorizationuri")
        scope = take("security.oauth2.client.scope")
        grant = take("security.oauth2.client.granttype")
        userinfo = take("security.oauth2.resource.userinfouri")
        take("security.oauth2.resource.prefertokeninfo")
        rs = "spring.security.oauth2.resourceserver"
        if jwk:
            c.put(f"{rs}.jwt.jwk-set-uri", jwk, doc=doc)
        elif keyval and "BEGIN PUBLIC KEY" in keyval:
            pem = f.parent / "legacy-oauth2-public.pem"
            write_file(pem, keyval.replace("\\n", "\n").strip() + "\n")
            c.put(f"{rs}.jwt.public-key-location", f"classpath:{pem.name}", doc=doc)
        elif keyval:
            mode = "hmac"
            c.put("app.legacy-oauth2.jwt.hmac-secret", keyval, doc=doc)
        elif keyuri:
            c.put(f"{rs}.jwt.jwk-set-uri", re.sub(r"/oauth/token_key/?$", "/oauth2/jwks", keyuri), doc=doc,
                  comment="spring-migrate: legacy /oauth/token_key is not JWKS; this assumes the authorization server was migrated to Spring Authorization Server")
        elif info:
            mode = "opaque"
            c.put(f"{rs}.opaquetoken.introspection-uri", info, doc=doc)
            if cid:
                c.put(f"{rs}.opaquetoken.client-id", cid, doc=doc)
            if csec:
                c.put(f"{rs}.opaquetoken.client-secret", csec, doc=doc)
        if rid and mode != "opaque":
            c.put(f"{rs}.jwt.audiences", rid, doc=doc)
        if tok or auth:
            reg, prov = "spring.security.oauth2.client.registration.legacy", "spring.security.oauth2.client.provider.legacy"
            if cid:
                c.put(f"{reg}.client-id", cid, doc=doc)
            if csec:
                c.put(f"{reg}.client-secret", csec, doc=doc)
            c.put(f"{reg}.provider", "legacy", doc=doc)
            c.put(f"{reg}.authorization-grant-type", grant or ("authorization_code" if auth else "client_credentials"), doc=doc)
            if scope:
                c.put(f"{reg}.scope", scope, doc=doc)
            if auth:
                c.put(f"{reg}.redirect-uri", "{baseUrl}/login/oauth2/code/{registrationId}", doc=doc)
                c.put(f"{prov}.authorization-uri", auth, doc=doc)
            if tok:
                c.put(f"{prov}.token-uri", tok, doc=doc)
            if userinfo:
                c.put(f"{prov}.user-info-uri", userinfo, doc=doc)
                c.put(f"{prov}.user-name-attribute", "name", doc=doc)
        if c.save():
            changes.append(f"{rel(f, root)}: security.oauth2.* -> spring.security.oauth2.* ({mode})")
    return mode, changes


def _rs_chain_method(body: str, mode: str) -> str:
    dsl = {"jwt": "oauth2.jwt(Customizer.withDefaults())", "hmac": "oauth2.jwt(Customizer.withDefaults())",
           "opaque": "oauth2.opaqueToken(Customizer.withDefaults())"}[mode]
    body = body.rstrip()
    if body and not body.endswith((";", "}")):
        body += ";"
    return ("@Bean\n    public SecurityFilterChain resourceServerSecurityFilterChain(HttpSecurity http) throws Exception {\n"
            + (body + "\n" if body.strip() else "        http.authorizeRequests().anyRequest().authenticated();\n")
            + f"        http.oauth2ResourceServer(oauth2 -> {dsl});\n        return http.build();\n    }}")


# ---- legacy OAuth2RestTemplate -> RestTemplate + OAuth2ClientHttpRequestInterceptor --------------------------------
LEGACY_DETAILS = {"ClientCredentialsResourceDetails": "client_credentials", "AuthorizationCodeResourceDetails": "authorization_code",
                  "ResourceOwnerPasswordResourceDetails": "password", "OAuth2ProtectedResourceDetails": None,
                  "BaseOAuth2ProtectedResourceDetails": None}
_DETAILS_RX = "|".join(LEGACY_DETAILS)
# legacy resource-details property (relaxed: lower case, no dashes) -> spring.security.oauth2.client.<part>.<id>.<key>
LEGACY_DETAILS_PROPS = {"clientid": ("registration", "client-id"), "clientsecret": ("registration", "client-secret"),
                        "accesstokenuri": ("provider", "token-uri"), "userauthorizationuri": ("provider", "authorization-uri")}
LEGACY_DETAILS_SETTERS = {"setClientId": "clientid", "setClientSecret": "clientsecret", "setAccessTokenUri": "accesstokenuri",
                          "setUserAuthorizationUri": "userauthorizationuri"}
# OAuth2RestTemplate API that RestTemplate does not have
LEGACY_REST_ONLY = r"getAccessToken|getOAuth2ClientContext|getResource|setAccessTokenProvider|setRetryBadAccessTokens|setAuthenticator"
_LEGACY_CLIENT_IMPORTS = (r"org\.springframework\.security\.oauth2\.client\.(?:OAuth2RestTemplate|OAuth2RestOperations|OAuth2ClientContext|"
                          r"DefaultOAuth2ClientContext|token\.[\w.]+|resource\.[\w.]+)|org\.springframework\.security\.oauth2\.common\.AuthenticationScheme|"
                          r"org\.springframework\.security\.oauth2\.config\.annotation\.web\.configuration\.EnableOAuth2Client")
_ANNOS = r"((?:@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s+)*)(?:(?:public|protected|private)\s+)?"
_NEW_INTERCEPTOR_IMPORTS = (
    ("OAuth2ClientHttpRequestInterceptor", "org.springframework.security.oauth2.client.web.client.OAuth2ClientHttpRequestInterceptor"),
    ("AuthorizedClientServiceOAuth2AuthorizedClientManager", "org.springframework.security.oauth2.client.AuthorizedClientServiceOAuth2AuthorizedClientManager"),
    ("OAuth2AuthorizedClientService", "org.springframework.security.oauth2.client.OAuth2AuthorizedClientService"),
    ("OAuth2AuthorizedClientManager", "org.springframework.security.oauth2.client.OAuth2AuthorizedClientManager"),
    ("OAuth2AuthorizedClientRepository", "org.springframework.security.oauth2.client.web.OAuth2AuthorizedClientRepository"),
    ("ClientRegistrationRepository", "org.springframework.security.oauth2.client.registration.ClientRegistrationRepository"),
    ("RestTemplate", "org.springframework.web.client.RestTemplate"),
    ("RestOperations", "org.springframework.web.client.RestOperations"))


def _param_decl(param: str) -> tuple[str, str]:
    """'@Qualifier("x") final Foo<Bar> name' -> ('Foo<Bar>', 'name')."""
    s = param.strip()
    while (m := re.match(r"@[\w.]+\s*", s)):
        k = m.end()
        if k < len(s) and s[k] == "(":
            k = balanced(s, k) + 1
        s = s[k:].lstrip()
    s = re.sub(r"^final\s+", "", s)
    parts = s.rsplit(None, 1)
    return (parts[0], parts[1]) if len(parts) == 2 else ("", s)


def _bean_methods(text: str, types: str):
    """(match, params_start, params_end, body_open, body_close) for @Bean methods returning one of `types` (regex)."""
    for m in re.finditer(_ANNOS + r"(?:static\s+)?(" + types + r")\s+(\w+)\s*\(", text):
        if "@Bean" not in m.group(1):
            continue
        pk = m.end() - 1
        pe = balanced(text, pk)
        tail = re.match(r"\s*(?:throws\s+[\w.,\s]+)?\{", text[pe + 1:]) if pe != -1 else None
        if not tail:
            continue
        ob = pe + tail.end()
        yield m, pk, pe, ob, balanced(text, ob, "{", "}")


def _registration_id(bean: str) -> str:
    base = re.sub(r"(?:OAuth2|Oauth2)?(?:Protected)?(?:Resource)?(?:Details)?$", "", bean) or bean
    return re.sub(r"(?<!^)(?=[A-Z])", "-", base).lower()


def _setter_value(expr: str, text: str) -> str | None:
    """A setter argument as a property value: a literal, a @Value("${..}") field (kept as placeholder) or a literal list."""
    expr = expr.strip()
    if re.fullmatch(r'"(?:[^"\\]|\\.)*"', expr):
        return unquote_java(expr)
    m = re.fullmatch(r"(?:this\.)?(\w+)", expr)
    if m:
        vm = re.search(r'@Value\s*\(\s*"(\$\{[^"]+\})"\s*\)\s*(?:private|protected|public)?\s*(?:final\s+)?[\w.<>]+\s+'
                       + re.escape(m.group(1)) + r"\s*[;=]", text)
        return vm.group(1) if vm else None
    m = re.fullmatch(r"(?:Arrays\.asList|List\.of|Collections\.singletonList)\s*\((.*)\)", expr, re.S)
    if m:
        items = [unquote_java(x.strip()) for x in split_top_level(m.group(1))]
        return ",".join(items) if items and all(i is not None for i in items) else None
    return None


def _legacy_details_beans(root: Path, srcs: list[tuple[Path, str]]) -> tuple[dict, list[str]]:
    """@Bean methods returning legacy resource details -> {bean: {grant, regid, props, path, method, ...}}."""
    beans, todo = {}, []
    for p, t in srcs:
        for m, pk, pe, ob, e in _bean_methods(t, _DETAILS_RX):
            body = t[ob + 1:e]
            name = m.group(3)
            info = {"grant": LEGACY_DETAILS[m.group(2)], "regid": _registration_id(name), "props": {}, "path": p, "method": name}
            cp = next((ann_attr(a, "prefix") or ann_attr(a, "value") for _, _, a in annotation_spans(m.group(1), "ConfigurationProperties")), None)
            if cp:
                info["prefix"] = unquote_java(cp)
            ok = pe == pk + 1 or not t[pk + 1:pe].strip()
            for sm_ in re.finditer(r"\b\w+\.(set\w+)\s*\(", body):
                k = sm_.end() - 1
                arg = body[k + 1:balanced(body, k)]
                setter = sm_.group(1)
                v = _setter_value(arg, t)
                if setter == "setId" and v and not v.startswith("${"):
                    info["regid"] = v
                elif setter == "setGrantType" and v:
                    info["grant"] = v
                elif setter == "setScope" and v is not None:
                    info["scope"] = v
                elif setter == "setClientAuthenticationScheme":
                    info["auth_method"] = "client_secret_post" if re.search(r"\bform\b", arg) else "client_secret_basic"
                elif setter == "setAuthenticationScheme":
                    if not re.search(r"\bheader\b", arg):
                        todo.append(f"{rel(p, root)}: {name}() sent the access token as {arg.strip()} - "
                                    f"OAuth2ClientHttpRequestInterceptor sends a Bearer header")
                elif setter in LEGACY_DETAILS_SETTERS and v is not None:
                    info["props"][LEGACY_DETAILS_SETTERS[setter]] = v
                elif setter != "setTokenName":
                    ok = False
            if ok:
                beans[name] = info
            else:
                info["unreadable"] = True
                beans[name] = info
                todo.append(f"{rel(p, root)}: {name}() builds its client details from values spring-migrate cannot read - "
                            f"define spring.security.oauth2.client.registration.{info['regid']}.* by hand")
    return beans, todo


def _legacy_details_config(root: Path, info: dict) -> list[str]:
    """Registration/provider properties for one resource details bean, in the main config of its module. Values bound
    with @ConfigurationProperties become placeholders on the legacy keys: every profile file and environment variable
    that set them still does."""
    rid = info["regid"]
    reg, prov = f"spring.security.oauth2.client.registration.{rid}", f"spring.security.oauth2.client.provider.{rid}"
    values = dict(info["props"])
    prefix = info.get("prefix")
    scope = info.get("scope")
    method = info.get("auth_method")
    if prefix:
        found: dict[str, str] = {}
        for f in config_files(root, include_test=False):
            c = ConfigFile(f)
            for e in c.keys_matching(re.escape(prefix) + r"\."):
                k = e["key"][len(prefix) + 1:].replace("-", "").replace("_", "").lower()
                if k in LEGACY_DETAILS_PROPS:
                    found.setdefault(k, e["key"])
                elif k == "scope" and scope is None:
                    scope = e["value"]
                elif re.fullmatch(r"scope\[\d+\]", k) and scope is None:
                    scope = ",".join(x["value"] for x in c.keys_matching(re.escape(prefix) + r"\.scope\[\d+\]$"))
                elif k == "clientauthenticationscheme" and method is None:
                    method = "client_secret_post" if e["value"].strip().lower() == "form" else "client_secret_basic"
        for k, legacy in found.items():
            values.setdefault(k, "${" + legacy + "}")
        for k, kebab in (("clientid", "client-id"), ("clientsecret", "client-secret"), ("accesstokenuri", "access-token-uri")):
            values.setdefault(k, "${" + prefix + "." + kebab + "}")
    c = main_config(root, module_of(info["path"], root))
    if c.get(f"{reg}.authorization-grant-type") is not None:
        return []
    comment = f"spring-migrate: was the {info['method']}() resource details of an OAuth2RestTemplate"
    for k, (part, key) in LEGACY_DETAILS_PROPS.items():
        if k in values:
            c.put(f"{reg if part == 'registration' else prov}.{key}", values[k], comment=comment)
            comment = None
    c.put(f"{reg}.provider", rid)
    c.put(f"{reg}.authorization-grant-type", info["grant"] or "client_credentials")
    if scope:
        c.put(f"{reg}.scope", scope)
    if method and method != "client_secret_basic":
        c.put(f"{reg}.client-authentication-method", method)
    if info["grant"] == "authorization_code":
        c.put(f"{reg}.redirect-uri", "{baseUrl}/login/oauth2/code/{registrationId}")
    return [f"{rel(c.path, root)}: OAuth2 client registration '{rid}' (from {info['method']}())"] if c.save() else []


def _oauth2_interceptor_lines(var: str, rid: str, grant: str) -> list[str]:
    if grant == "authorization_code":
        return ["OAuth2ClientHttpRequestInterceptor oauth2 = new OAuth2ClientHttpRequestInterceptor(authorizedClientManager);",
                f"oauth2.setClientRegistrationIdResolver(request -> \"{rid}\");",
                "oauth2.setAuthorizationFailureHandler(OAuth2ClientHttpRequestInterceptor.authorizationFailureHandler(authorizedClientRepository));",
                f"{var}.getInterceptors().add(oauth2);"]
    return ["// client credentials need no web request: tokens are kept in the OAuth2AuthorizedClientService",
            "OAuth2ClientHttpRequestInterceptor oauth2 = new OAuth2ClientHttpRequestInterceptor(",
            "        new AuthorizedClientServiceOAuth2AuthorizedClientManager(clientRegistrations, authorizedClients));",
            f"oauth2.setClientRegistrationIdResolver(request -> \"{rid}\");",
            "oauth2.setAuthorizationFailureHandler(OAuth2ClientHttpRequestInterceptor.authorizationFailureHandler(authorizedClients));",
            f"{var}.getInterceptors().add(oauth2);"]


def _rewrite_oauth2_rest_bean(t: str, m, pk: int, pe: int, ob: int, e: int, rid: str, grant: str) -> str | None:
    """One @Bean method: new OAuth2RestTemplate(...) -> new RestTemplate() + interceptor; parameters and return type adjusted."""
    body = t[ob + 1:e]
    ind = re.search(r"\n([ \t]*)\S", body)
    ind = ind.group(1) if ind else "        "
    ret = re.search(r"\breturn\s+new\s+OAuth2RestTemplate\s*\((?:[^()]|\([^()]*\))*\)\s*;", body)
    decl = re.search(r"\b(?:OAuth2RestTemplate|OAuth2RestOperations|RestTemplate|RestOperations|var)\s+(\w+)\s*=\s*"
                     r"new\s+OAuth2RestTemplate\s*\((?:[^()]|\([^()]*\))*\)\s*;", body)
    if ret:
        lines = ["RestTemplate restTemplate = new RestTemplate();"] + _oauth2_interceptor_lines("restTemplate", rid, grant) + ["return restTemplate;"]
        body = body[:ret.start()] + ("\n" + ind).join(lines) + body[ret.end():]
    elif decl:
        var = decl.group(1)
        body = body[:decl.start()] + f"RestTemplate {var} = new RestTemplate();" + body[decl.end():]
        r2 = re.search(r"\breturn\s+" + re.escape(var) + r"\s*;", body)
        if not r2:
            return None
        body = body[:r2.start()] + ("\n" + ind).join(_oauth2_interceptor_lines(var, rid, grant) + [r2.group(0)]) + body[r2.end():]
    else:
        return None
    params = [x for x in split_top_level(t[pk + 1:pe]) if x.strip()]
    keep = [x for x in params if not re.search(r"\b(?:" + _DETAILS_RX + r"|OAuth2ClientContext)\b", x)]
    keep += (["OAuth2AuthorizedClientManager authorizedClientManager", "OAuth2AuthorizedClientRepository authorizedClientRepository"]
             if grant == "authorization_code" else
             ["ClientRegistrationRepository clientRegistrations", "OAuth2AuthorizedClientService authorizedClients"])
    rtype = {"OAuth2RestTemplate": "RestTemplate", "OAuth2RestOperations": "RestOperations"}.get(m.group(2), m.group(2))
    return (t[:m.start(2)] + rtype + t[m.end(2):pk + 1] + ", ".join(keep) + t[pe:ob + 1] + body + t[e:])


def cm_oauth2_rest_template(root: Path) -> tuple[list[str], list[str]]:
    """OAuth2RestTemplate beans -> RestTemplate + OAuth2ClientHttpRequestInterceptor (Spring Security 6.4+), their resource
    details -> spring.security.oauth2.client registrations, OAuth2RestTemplate injection points -> RestTemplate.
    All or nothing: a bean spring-migrate cannot convert leaves every OAuth2RestTemplate as it is (and reported)."""
    changes, todo = [], []
    srcs = [(p, read(p) or "") for p in java_sources(root)]
    if not any(re.search(r"\bOAuth2Rest(?:Template|Operations)\b", t) for _, t in srcs):
        return [], []
    is_main = lambda p: "/src/main/" in p.as_posix()
    details, todo_d = _legacy_details_beans(root, [(p, t) for p, t in srcs if is_main(p)])
    sso = any("@EnableOAuth2Sso" in t for _, t in srcs)
    new_texts = dict(srcs)
    converted: dict[str, tuple[str, str, Path]] = {}   # bean method -> (registration id, grant, file)
    used: set[str] = set()
    failed = []
    for p, _ in srcs:
        if not is_main(p):
            continue
        while True:   # one bean per pass: offsets move with every rewrite
            t = new_texts[p]
            hit = None
            for m, pk, pe, ob, e in _bean_methods(t, r"OAuth2RestTemplate|OAuth2RestOperations|RestTemplate|RestOperations"):
                if m.group(3) not in converted and m.group(3) not in failed and re.search(r"new\s+OAuth2RestTemplate\s*\(", t[ob:e]):
                    hit = (m, pk, pe, ob, e)
                    break
            if not hit:
                break
            m, pk, pe, ob, e = hit
            name = m.group(3)
            nm = re.search(r"new\s+OAuth2RestTemplate\s*\(", t[ob:e])
            k = ob + nm.end() - 1
            src = (split_top_level(t[k + 1:balanced(t, k)]) or [""])[0].strip()
            ptypes = {n: ty for ty, n in (_param_decl(x) for x in split_top_level(t[pk + 1:pe]) if x.strip())}
            bean, ptype = None, ptypes.get(src)
            if (mc := re.fullmatch(r"(?:this\.)?(\w+)\s*\(\s*\)", src)) and mc.group(1) in details:
                bean = mc.group(1)
            elif ptype in LEGACY_DETAILS:
                cands = [b for b in details if b == src] or [b for b, i in details.items()
                                                            if LEGACY_DETAILS[ptype] in (None, i["grant"])]
                # no details bean of the project's own: the legacy auto-configuration bound security.oauth2.client.*
                bean = cands[0] if len(cands) == 1 else "<boot>" if not cands else None
            if bean not in (None, "<boot>") and details[bean].get("unreadable"):
                bean = None
            if bean is None:
                failed.append(name)
                todo.append(f"{rel(p, root)}: {name}() - OAuth2RestTemplate built from resource details spring-migrate cannot trace")
                continue
            if bean == "<boot>":   # security.oauth2.client.* bound by the legacy auto-configuration -> registration 'legacy'
                rid = "legacy"
                grant = LEGACY_DETAILS.get(ptype) or (main_config(root, module_of(p, root)).get(
                    "spring.security.oauth2.client.registration.legacy.authorization-grant-type")
                    or ("authorization_code" if sso else "client_credentials"))
            else:
                rid, grant = details[bean]["regid"], details[bean]["grant"] or "client_credentials"
            if grant == "password":
                failed.append(name)
                todo.append(f"{rel(p, root)}: {name}() uses the password grant, which Spring Security 7 removed - switch the client to "
                            f"client_credentials (or token exchange)")
                continue
            nt = _rewrite_oauth2_rest_bean(t, m, pk, pe, ob, e, rid, grant)
            if nt is None:
                failed.append(name)
                todo.append(f"{rel(p, root)}: {name}() - OAuth2RestTemplate construction not recognized")
                continue
            if re.search(r"\b(?:" + LEGACY_REST_ONLY + r")\s*\(", t[ob:e]):
                todo.append(f"{rel(p, root)}: {name}() uses OAuth2RestTemplate-only API - the interceptor fetches tokens itself")
            new_texts[p] = nt
            converted[name] = (rid, grant, p)
            if bean != "<boot>":
                used.add(bean)
    left = [rel(p, root) for p, t in new_texts.items() if is_main(p) and re.search(r"new\s+OAuth2RestTemplate\s*\(", t)]
    todo += [f"{rel(p, root)}: test constructs an OAuth2RestTemplate - use a RestTemplate (with a mocked OAuth2AuthorizedClientManager)"
             for p, t in new_texts.items() if not is_main(p) and re.search(r"new\s+OAuth2RestTemplate\s*\(", t)]
    if failed or left:
        todo += todo_d
        todo.append("OAuth2RestTemplate left unchanged everywhere (converted all or nothing, so beans and injection points stay "
                    "consistent): " + ", ".join(sorted(set(left))) + " - use RestTemplate with OAuth2ClientHttpRequestInterceptor "
                    "and a spring.security.oauth2.client registration")
        return [], todo
    # registrations, and resource details beans that only fed the converted templates
    def without_details_beans(text):
        out, pos = [], 0
        for mm, _, _, _, ee in _bean_methods(text, _DETAILS_RX):
            out.append(text[pos:mm.start()])
            pos = ee + 1
        return re.sub(r"^\s*import.*$", "", "".join(out) + text[pos:], flags=re.M)
    rest = [without_details_beans(tt) for pp, tt in new_texts.items() if is_main(pp)]
    type_used = any(re.search(r"\b(?:" + _DETAILS_RX + r")\b", x) for x in rest)
    for bean in sorted(used):
        info = details[bean]
        changes += _legacy_details_config(root, info)
        if type_used or any(re.search(r"\b" + re.escape(bean) + r"\b", x) for x in rest):
            todo.append(f"{rel(info['path'], root)}: {bean}() is still used elsewhere - it needs the removed legacy OAuth2 library; "
                        f"read the values from the registration '{info['regid']}' instead")
            continue
        t = new_texts[info["path"]]
        span = next(((mm.start(), ee + 1) for mm, _, _, _, ee in _bean_methods(t, _DETAILS_RX) if mm.group(3) == bean), None)
        if span:
            s = t.rfind("\n", 0, span[0]) + 1
            tail = t[span[1]:]
            tail = tail[tail.index("\n") + 1:] if tail.strip(" \t").startswith("\n") else tail
            if t[:s].endswith("\n\n") and tail.startswith("\n"):
                tail = tail[1:]
            new_texts[info["path"]] = t[:s] + tail
    if "legacy" in {r for r, _, _ in converted.values()} and not any(
            ConfigFile(f).keys_matching(r"spring\.security\.oauth2\.client\.registration\.legacy\.") for f in config_files(root, include_test=False)):
        todo.append("OAuth2RestTemplate now uses the client registration 'legacy' - define spring.security.oauth2.client.registration.legacy.*")
    others = sum(1 for p, t in new_texts.items() if is_main(p)
                 for _ in _bean_methods(t, r"RestTemplate|RestOperations")) - len(converted)
    for p, t0 in srcs:
        t = new_texts[p]
        if t == t0 and not re.search(r"\bOAuth2Rest(?:Template|Operations)\b|@EnableOAuth2Client", t):
            continue
        if others > 0 and len(converted) == 1:
            # an OAuth2RestTemplate injection point was unique by type; with other RestTemplate beans it needs the name now
            bean = next(iter(converted))
            def qualify(mm):
                before = t[max(0, mm.start() - 120):mm.start()]
                if re.search(r"@Qualifier\s*\([^)]*\)\s*(?:final\s+)?$", before):
                    return mm.group(0)
                return f'@Qualifier("{bean}") {mm.group(0)}'
            t = re.sub(r"(?<![@\w.])OAuth2Rest(?:Template|Operations)(?=\s+\w+\s*[,);])", qualify, t)
            if '@Qualifier("' + bean + '")' in t:
                t = add_import(t, "org.springframework.beans.factory.annotation.Qualifier")
                if re.search(r"@(?:RequiredArgsConstructor|AllArgsConstructor)\b", t):
                    _lombok_copyable_qualifier(root, p)
        if re.search(r"\b\w+\s*\.\s*(?:" + LEGACY_REST_ONLY + r")\s*\(", t) and re.search(r"\bOAuth2Rest(?:Template|Operations)\b", t):
            todo.append(f"{rel(p, root)}: calls OAuth2RestTemplate-only API (getAccessToken/getOAuth2ClientContext...) - "
                        f"the OAuth2ClientHttpRequestInterceptor fetches and refreshes tokens itself")
        t = remove_import(t, _LEGACY_CLIENT_IMPORTS)
        t = re.sub(r"\bOAuth2RestTemplate\b", "RestTemplate", t)
        t = re.sub(r"\bOAuth2RestOperations\b", "RestOperations", t)
        t, _ = remove_annotation(t, "EnableOAuth2Client")
        t = drop_unused_imports(t, ["org.springframework.boot.context.properties.ConfigurationProperties",
                                    "org.springframework.beans.factory.annotation.Autowired"])
        code = re.sub(r"^\s*import.*$", "", t, flags=re.M)
        for simple, fq in _NEW_INTERCEPTOR_IMPORTS:
            if re.search(r"\b" + simple + r"\b", code):
                t = add_import(t, fq)
        if re.search(r"\b(?:OAuth2ClientContext|" + _DETAILS_RX + r")\b", code):
            todo.append(f"{rel(p, root)}: still uses legacy OAuth2 client types (OAuth2ClientContext / resource details) - "
                        f"replace them by the spring.security.oauth2.client registration")
        if write_if_changed(p, t0, t):
            beans = [f"{n}(): OAuth2RestTemplate -> RestTemplate + OAuth2ClientHttpRequestInterceptor (registration '{r}', {g})"
                     for n, (r, g, f) in converted.items() if f == p]
            changes.append(f"{rel(p, root)}: " + ("; ".join(beans) or "OAuth2RestTemplate -> RestTemplate"))
    return changes, todo + todo_d


def _lombok_copyable_qualifier(root: Path, p: Path) -> None:
    """Lombok copies @Qualifier from a field to the generated constructor parameter only when lombok.config says so."""
    cfg = module_of(p, root) / "lombok.config"
    t = read(cfg) or ""
    line = "lombok.copyableAnnotations += org.springframework.beans.factory.annotation.Qualifier"
    if line not in t:
        write_file(cfg, (t.rstrip("\n") + "\n" if t.strip() else "") + line + "\n")


def _add_oauth2_login(root: Path, skip: set[Path]) -> tuple[list[str], list[str]]:
    """@EnableOAuth2Sso on a class without configure(HttpSecurity): add oauth2Login to the project's only security chain;
    with no chain at all Boot's default one (all requests authenticated + oauth2Login) applies, as @EnableOAuth2Sso did."""
    rx = re.compile(r"(?:void\s+configure|SecurityFilterChain\s+\w+)\s*\(\s*(?:final\s+)?HttpSecurity\s+(\w+)\s*\)"
                    r"(?:\s*throws\s+[\w.]+(?:\s*,\s*[\w.]+)*)?\s*\{")
    chains = [(p, m) for p in java_sources(root, main_only=True) if p not in skip for m in rx.finditer(read(p) or "")]
    if not chains:
        return ["@EnableOAuth2Sso: no security chain of your own - Boot's default one secures every request with oauth2Login"], []
    if len(chains) > 1:
        return [], ["@EnableOAuth2Sso removed - add `.oauth2Login(Customizer.withDefaults())` to the SecurityFilterChain that served the "
                    "SSO login (several found: " + ", ".join(sorted({rel(p, root) for p, _ in chains})) + ")"]
    p, m = chains[0]
    t = read(p) or ""
    if ".oauth2Login(" in t:
        return [], []
    new = add_import(t[:m.end()] + f"\n        {m.group(1)}.oauth2Login(Customizer.withDefaults());" + t[m.end():],
                     "org.springframework.security.config.Customizer")
    write_if_changed(p, t, new)
    return [f"{rel(p, root)}: oauth2Login added (was @EnableOAuth2Sso)"], []


def cm_legacy_oauth2(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    srcs = [p for p in java_sources(root) if re.search(r"org\.springframework\.security\.oauth2\.(?:config|provider|client)|@EnableOAuth2Sso|#oauth2\.", read(p) or "")]
    has_rs = any("ResourceServerConfigurerAdapter" in (read(p) or "") or "@EnableResourceServer" in (read(p) or "") for p in srcs)
    has_as = any("AuthorizationServerConfigurerAdapter" in (read(p) or "") or "@EnableAuthorizationServer" in (read(p) or "") for p in srcs)
    has_sso = any("@EnableOAuth2Sso" in (read(p) or "") or "OAuth2RestTemplate" in (read(p) or "") for p in srcs)
    if not (srcs or any(LEGACY_OAUTH_DEP(g, a) for bf in build_files(root) for _, _, g, a in pom_dependency_blocks(read(bf) or ""))):
        return [], []
    mode = "jwt"
    if has_rs or has_sso:
        mode, cc = _legacy_rs_mode(root)
        changes += cc
    sso_elsewhere: set[Path] = set()
    for p in srcs:
        t = read(p) or ""
        new = t
        # SpEL: #oauth2.hasScope('x') -> hasAuthority('SCOPE_x')
        new = re.sub(r"#oauth2\.hasScope\(\s*'([^']+)'\s*\)", r"hasAuthority('SCOPE_\1')", new)
        new = re.sub(r"#oauth2\.hasAnyScope\(([^)]*)\)", lambda m: "hasAnyAuthority(" + re.sub(r"'([^']+)'", r"'SCOPE_\1'", m.group(1)) + ")", new)
        new = re.sub(r"#oauth2\.(?:isOAuth|isUser|isClient)\(\)", "isAuthenticated()", new)
        if "ResourceServerConfigurerAdapter" in new:
            new, _ = remove_annotation(new, "EnableResourceServer")
            new = re.sub(r"\s+extends\s+ResourceServerConfigurerAdapter\b", "", new)
            # drop configure(ResourceServerSecurityConfigurer)
            cls = re.search(r"\bclass\s+\w+[^{]*\{", new)
            if not cls or any(balanced(new, m.end() - 1, "{", "}") < 0 for m in re.finditer(
                    r"\bvoid\s+configure\s*\([^)]*\)(?:\s*throws\s+[\w.]+)?\s*\{", new)):
                todo.append(f"{rel(p, root)}: ResourceServerConfigurerAdapter not converted - the class could not be read "
                            f"(unbalanced braces?); convert it to a SecurityFilterChain bean by hand")
                continue
            for m in reversed(list(re.finditer(r"(?:@Override\s+)?public\s+void\s+configure\s*\(\s*(?:final\s+)?ResourceServerSecurityConfigurer\s+\w+\s*\)(?:\s*throws\s+[\w.]+)?\s*\{", new))):
                e = balanced(new, m.end() - 1, "{", "}")
                body = new[m.end():e]
                rid = re.search(r"\.resourceId\(\s*\"([^\"]+)\"", body)
                if rid:
                    c = main_config(root, module_of(p, root))
                    if c.get("spring.security.oauth2.resourceserver.jwt.audiences") is None:
                        c.put("spring.security.oauth2.resourceserver.jwt.audiences", rid.group(1))
                        c.save()
                if re.sub(r"\w+\.resourceId\([^)]*\)\s*;|\s", "", body):
                    todo.append(f"{rel(p, root)}: ResourceServerSecurityConfigurer settings besides resourceId were dropped: {body.strip()[:120]}")
                s = new.rfind("\n", 0, m.start()) + 1
                new = new[:s] + new[e + 2:] if new[e + 1:e + 2] == "\n" else new[:s] + new[e + 1:]
            m = re.search(r"(?:@Override\s+)?public\s+void\s+configure\s*\(\s*(?:final\s+)?HttpSecurity\s+(\w+)\s*\)(?:\s*throws\s+[\w.]+)?\s*\{", new)
            if m:
                e = balanced(new, m.end() - 1, "{", "}")
                body = new[m.end():e].rstrip()
                if m.group(1) != "http":
                    body = re.sub(r"\b" + m.group(1) + r"\b", "http", body)
                new = new[:m.start()] + _rs_chain_method(body.strip("\n"), mode) + new[e + 1:]
            else:
                cls = re.search(r"\bclass\s+\w+[^{]*\{", new)
                new = new[:cls.end()] + "\n    " + _rs_chain_method("", mode) + "\n" + new[cls.end():]
            if mode != "opaque" and "JwtAuthenticationConverter jwtAuthenticationConverter" not in new:
                last = new.rstrip().rfind("}")
                new = new[:last] + JWT_CONVERTER_BEAN + ("" if mode != "hmac" else HMAC_DECODER_BEAN) + new[last:]
            imps = ["org.springframework.context.annotation.Bean", "org.springframework.security.config.Customizer",
                    "org.springframework.security.web.SecurityFilterChain"]
            if mode != "opaque":
                imps += ["java.util.ArrayList", "java.util.Collection", "org.springframework.security.core.GrantedAuthority",
                         "org.springframework.security.oauth2.server.resource.authentication.JwtAuthenticationConverter",
                         "org.springframework.security.oauth2.server.resource.authentication.JwtGrantedAuthoritiesConverter"]
            if mode == "hmac":
                imps += ["java.nio.charset.StandardCharsets", "javax.crypto.spec.SecretKeySpec", "org.springframework.beans.factory.annotation.Value",
                         "org.springframework.security.oauth2.jwt.JwtDecoder", "org.springframework.security.oauth2.jwt.NimbusJwtDecoder"]
            for i in imps:
                new = add_import(new, i)
            new = remove_import(new, r"org\.springframework\.security\.oauth2\.config\.annotation\.web\.(?:configuration|configurers)\.[\w.]+")
        if "@EnableOAuth2Sso" in new:
            new, _ = remove_annotation(new, "EnableOAuth2Sso")
            new = remove_import(new, r"org\.springframework\.boot\.autoconfigure\.security\.oauth2\.client\.EnableOAuth2Sso")
            m = re.search(r"void\s+configure\s*\(\s*(?:final\s+)?HttpSecurity\s+(\w+)\s*\)(?:\s*throws\s+[\w.]+)?\s*\{", new)
            if m and ".oauth2Login(" not in new:
                new = new[:m.end()] + f"\n        {m.group(1)}.oauth2Login(Customizer.withDefaults());" + new[m.end():]
                new = add_import(new, "org.springframework.security.config.Customizer")
            elif not m:
                sso_elsewhere.add(p)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: legacy spring-security-oauth2 -> Spring Security OAuth2 ({mode})")
    if sso_elsewhere:
        c_, t_ = _add_oauth2_login(root, set())
        changes += c_
        todo += t_
    c_, t_ = cm_oauth2_rest_template(root)
    changes += c_
    todo += t_
    for bf in list(build_files(root)):
        t = read(bf) or ""
        if has_as:
            # the legacy server code still needs these jars to compile until cm_authorization_server replaces it
            new = t
            if has_rs:
                new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-oauth2-resource-server")
            if has_sso:
                new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-oauth2-client")
            write_if_changed(bf, t, new)
            continue
        new, removed = build_remove_deps(bf, t, LEGACY_OAUTH_DEP)
        if not removed:
            if write_if_changed(bf, t, new):
                changes.append(f"{rel(bf, root)}: removed spring-security-oauth2 from <dependencyManagement>")
            continue
        if has_rs:
            new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-oauth2-resource-server")
        if has_sso:
            new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-oauth2-client")
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: removed {', '.join(removed)}; added the Spring Security OAuth2 starter(s)")
    if has_rs and has_as is False and changes:
        todo.append("OAuth2 resource server: tokens are now validated by Spring Security (signature, exp, aud if configured). "
                    "Legacy principals used the `user_name` claim; the new principal name is `sub`.")
    return changes, todo

def _call_args(seg: str, name: str) -> list[str] | None:
    m = re.search(r"\." + name + r"\s*\(", seg)
    if not m:
        return None
    k = m.end() - 1
    e = balanced(seg, k)
    return split_top_level(seg[k + 1:e]) if e != -1 else None


LEGACY_GRANTS = {"client_credentials": "CLIENT_CREDENTIALS", "authorization_code": "AUTHORIZATION_CODE", "refresh_token": "REFRESH_TOKEN"}


def _legacy_clients(body: str):
    """Parse clients.inMemory().withClient(..)...and().withClient(..)... -> list of dicts."""
    m = re.search(r"\.inMemory\s*\(\s*\)", body)
    if not m:
        return None
    chain = body[m.end():]
    end = chain.find(";")
    chain = chain[:end] if end != -1 else chain
    out = []
    for seg in re.split(r"\.withClient\s*\(", chain)[1:]:
        e = balanced("(" + seg, 0)
        cid = seg[:e - 1].strip()
        rest = seg[e:]
        c = {"id": cid, "secret": None, "grants": [], "scopes": [], "redirects": [], "access": None, "refresh": None,
             "auto": None, "authorities": []}
        if (a := _call_args(rest, "secret")):
            c["secret"] = a[0]
        for key, call in (("grants", "authorizedGrantTypes"), ("scopes", "scopes"), ("redirects", "redirectUris"), ("authorities", "authorities")):
            c[key] = [unquote_java(x) for x in (_call_args(rest, call) or [])]
        if (a := _call_args(rest, "accessTokenValiditySeconds")):
            c["access"] = a[0]
        if (a := _call_args(rest, "refreshTokenValiditySeconds")):
            c["refresh"] = a[0]
        if (a := _call_args(rest, "autoApprove")):
            c["auto"] = a
        out.append(c)
    return out


def _sas_client(c: dict, encoder: bool, todo: list, where: str, opaque: bool) -> str:
    sec = c["secret"]
    if sec:
        enc = re.match(r"\w+(?:\(\))?\.encode\s*\(\s*(\"[^\"]*\")\s*\)$", sec)
        if enc:
            sec = f"passwordEncoder.encode({enc.group(1)})" if encoder else '"{noop}' + unquote_java(enc.group(1)) + '"'
    grants = []
    for g in c["grants"]:
        if g in LEGACY_GRANTS:
            grants.append(LEGACY_GRANTS[g])
        else:
            todo.append(f"{where}: client {c['id']}: grant type `{g}` does not exist in OAuth 2.1 / Spring Authorization Server and was dropped "
                        + ("(move clients to authorization_code + PKCE or client_credentials)" if g == "password" else ""))
    L = [f"RegisteredClient.withId({c['id']})", f"                .clientId({c['id']})"]
    if sec:
        L.append(f"                .clientSecret({sec})")
        L.append("                .clientAuthenticationMethod(ClientAuthenticationMethod.CLIENT_SECRET_BASIC)")
        L.append("                .clientAuthenticationMethod(ClientAuthenticationMethod.CLIENT_SECRET_POST)")
    else:
        L.append("                .clientAuthenticationMethod(ClientAuthenticationMethod.NONE)")
    for g in grants:
        L.append(f"                .authorizationGrantType(AuthorizationGrantType.{g})")
    for r in c["redirects"]:
        L.append(f'                .redirectUri("{r}")')
    for s in c["scopes"]:
        L.append(f'                .scope("{s}")')
    # spring-security-oauth2 defaults: access 12h, refresh 30d; consent unless autoApprove(true)
    access = c["access"] or "43200"
    refresh = c["refresh"] or "2592000"
    fmt = "\n                        .accessTokenFormat(OAuth2TokenFormat.REFERENCE)" if opaque else ""
    L.append(f"                .tokenSettings(TokenSettings.builder()\n                        .accessTokenTimeToLive(Duration.ofSeconds({access}))\n"
             f"                        .refreshTokenTimeToLive(Duration.ofSeconds({refresh})){fmt}\n                        .build())")
    auto = c["auto"]
    consent = not (auto and auto[0].strip() == "true")
    if auto and auto[0].strip() not in ("true", "false"):
        todo.append(f"{where}: client {c['id']}: autoApprove({', '.join(auto)}) for some scopes only - consent is now required for all scopes")
    if "AUTHORIZATION_CODE" in grants:
        L.append(f"                .clientSettings(ClientSettings.builder().requireAuthorizationConsent({str(consent).lower()}).build())")
    L.append("                .build()")
    return "\n".join(L)


# Spring Authorization Server 1.x (Boot 3.5) vs. Spring Security 7 (Boot 4), where the configurer moved into spring-security-config
SAS1_CONFIGURER = "org.springframework.security.oauth2.server.authorization.config.annotation.web.configurers.OAuth2AuthorizationServerConfigurer"
SAS7_CONFIGURER = "org.springframework.security.config.annotation.web.configurers.oauth2.server.authorization.OAuth2AuthorizationServerConfigurer"


def fix_sas_configurer_package(root: Path) -> list[str]:
    changes = []
    old_pkg = SAS1_CONFIGURER.rsplit(".", 1)[0] + "."
    new_pkg = SAS7_CONFIGURER.rsplit(".", 1)[0] + "."
    for p in java_sources(root):
        t = read(p) or ""
        if old_pkg in t:
            new = t.replace(old_pkg, new_pkg)
            if write_if_changed(p, t, new):
                changes.append(f"{rel(p, root)}: Authorization Server configurers -> Spring Security 7 package")
    return changes


SAS_IMPORTS = [
    "java.time.Duration", "java.util.UUID", "org.springframework.context.annotation.Bean", "org.springframework.context.annotation.Configuration",
    "org.springframework.core.Ordered", "org.springframework.core.annotation.Order", "org.springframework.http.MediaType",
    "org.springframework.security.config.Customizer", "org.springframework.security.config.annotation.web.builders.HttpSecurity",
    SAS1_CONFIGURER,
    "org.springframework.security.oauth2.core.AuthorizationGrantType", "org.springframework.security.oauth2.core.ClientAuthenticationMethod",
    "org.springframework.security.oauth2.server.authorization.client.InMemoryRegisteredClientRepository",
    "org.springframework.security.oauth2.server.authorization.client.RegisteredClient",
    "org.springframework.security.oauth2.server.authorization.client.RegisteredClientRepository",
    "org.springframework.security.oauth2.server.authorization.settings.AuthorizationServerSettings",
    "org.springframework.security.oauth2.server.authorization.settings.ClientSettings",
    "org.springframework.security.oauth2.server.authorization.settings.OAuth2TokenFormat",
    "org.springframework.security.oauth2.server.authorization.settings.TokenSettings",
    "org.springframework.security.oauth2.server.authorization.token.JwtEncodingContext",
    "org.springframework.security.oauth2.server.authorization.token.OAuth2TokenCustomizer",
    "org.springframework.security.web.SecurityFilterChain",
    "org.springframework.security.web.authentication.LoginUrlAuthenticationEntryPoint",
    "org.springframework.security.web.util.matcher.MediaTypeRequestMatcher",
    "com.nimbusds.jose.jwk.JWKSet", "com.nimbusds.jose.jwk.source.ImmutableJWKSet", "com.nimbusds.jose.jwk.source.JWKSource",
    "com.nimbusds.jose.proc.SecurityContext",
]


def _sas_class(pkg: str, cls: str, fields: list[str], clients: list[str], key: dict, encoder: bool, default_chain: bool) -> str:
    imps = list(SAS_IMPORTS)
    if encoder:
        imps.append("org.springframework.security.crypto.password.PasswordEncoder")
    if key["kind"] in ("hmac", "either"):
        imps += ["com.nimbusds.jose.JWSAlgorithm", "com.nimbusds.jose.jwk.OctetSequenceKey", "java.nio.charset.StandardCharsets",
                 "javax.crypto.spec.SecretKeySpec", "org.springframework.security.oauth2.jose.jws.MacAlgorithm"]
    if key["kind"] != "hmac":
        imps += ["com.nimbusds.jose.jwk.RSAKey", "java.security.KeyPair", "java.security.interfaces.RSAPrivateKey", "java.security.interfaces.RSAPublicKey"]
        if key["kind"] == "keystore":
            imps += ["java.io.InputStream", "java.security.KeyStore", "java.security.PrivateKey", "org.springframework.core.io.ClassPathResource"]
        elif key["kind"] in ("pem", "either"):
            imps += ["java.security.KeyFactory", "java.security.interfaces.RSAPrivateCrtKey", "java.security.spec.PKCS8EncodedKeySpec",
                     "java.security.spec.RSAPublicKeySpec", "java.util.Arrays", "java.util.Base64"]
            if key["kind"] == "either":
                imps.append("com.nimbusds.jose.jwk.JWK")
        else:
            imps += ["java.security.KeyPairGenerator"]
    if any("@Value" in f for f in fields):
        imps.append("org.springframework.beans.factory.annotation.Value")
    out = [f"package {pkg};", ""] + [f"import {i};" for i in sorted(set(imps))] + ["",
        "/**",
        " * Migrated by spring-migrate from spring-security-oauth2 (@EnableAuthorizationServer) to Spring Authorization Server.",
        " * The legacy endpoint paths (/oauth/token, /oauth/authorize, /oauth/check_token) are kept so clients keep working;",
        " * token lifetimes default to the legacy values (access 12h, refresh 30 days) unless the client set them.",
        " */",
        "@Configuration",
        f"public class {cls} {{"]
    for f in fields:
        out += ["", "    " + f.strip()]
    out += ["",
        "    @Bean",
        "    @Order(Ordered.HIGHEST_PRECEDENCE)",
        "    public SecurityFilterChain authorizationServerSecurityFilterChain(HttpSecurity http) throws Exception {",
        "        OAuth2AuthorizationServerConfigurer authorizationServer = new OAuth2AuthorizationServerConfigurer();",
        "        http.securityMatcher(authorizationServer.getEndpointsMatcher())",
        "                .with(authorizationServer, Customizer.withDefaults())",
        "                .authorizeHttpRequests(authorize -> authorize.anyRequest().authenticated())",
        "                .csrf(csrf -> csrf.ignoringRequestMatchers(authorizationServer.getEndpointsMatcher()))",
        "                .exceptionHandling(exceptions -> exceptions.defaultAuthenticationEntryPointFor(",
        "                        new LoginUrlAuthenticationEntryPoint(\"/login\"), new MediaTypeRequestMatcher(MediaType.TEXT_HTML)));",
        "        return http.build();",
        "    }"]
    if default_chain:
        out += ["",
            "    /** Login for the authorization-code flow (the legacy server relied on Boot's default security). */",
            "    @Bean",
            "    @Order(Ordered.HIGHEST_PRECEDENCE + 1)",
            "    public SecurityFilterChain defaultSecurityFilterChain(HttpSecurity http) throws Exception {",
            "        http.authorizeHttpRequests(authorize -> authorize.anyRequest().authenticated())",
            "                .formLogin(Customizer.withDefaults())",
            "                .httpBasic(Customizer.withDefaults());",
            "        return http.build();",
            "    }"]
    out += ["",
        "    @Bean",
        f"    public RegisteredClientRepository registeredClientRepository({'PasswordEncoder passwordEncoder' if encoder else ''}) {{",
        "        return new InMemoryRegisteredClientRepository(" + ",\n                ".join(clients) + ");",
        "    }",
        ""]
    if key["kind"] == "hmac":
        out += ["    /** Same HMAC key the legacy JwtAccessTokenConverter signed with, so existing resource servers still verify tokens. */",
            "    @Bean",
            "    public JWKSource<SecurityContext> jwkSource() {",
            f"        byte[] secret = ({key['expr']}).trim().getBytes(StandardCharsets.UTF_8);",
            "        OctetSequenceKey jwk = new OctetSequenceKey.Builder(new SecretKeySpec(secret, \"HmacSHA256\"))",
            "                .keyID(UUID.nameUUIDFromBytes(secret).toString()).algorithm(JWSAlgorithm.HS256).build();",
            "        return new ImmutableJWKSet<>(new JWKSet(jwk));",
            "    }",
            "",
            "    @Bean",
            "    public OAuth2TokenCustomizer<JwtEncodingContext> legacyTokenCustomizer() {",
            "        return context -> {",
            "            context.getJwsHeader().algorithm(MacAlgorithm.HS256);",
            "            context.getClaims().claim(\"client_id\", context.getRegisteredClient().getClientId());",
            "        };",
            "    }"]
    elif key["kind"] == "either":
        out += ["    /** The key the legacy JwtAccessTokenConverter signed with: a PEM private key means RSA, anything else is an HMAC secret. */",
            "    @Bean",
            "    public JWKSource<SecurityContext> jwkSource() throws Exception {",
            f"        String legacyKey = ({key['expr']}).trim();",
            "        JWK jwk;",
            "        if (legacyKey.startsWith(\"-----BEGIN\")) {",
            "            KeyPair keyPair = pemKeyPair(legacyKey);",
            "            jwk = new RSAKey.Builder((RSAPublicKey) keyPair.getPublic()).privateKey((RSAPrivateKey) keyPair.getPrivate())",
            "                    .keyID(UUID.nameUUIDFromBytes(keyPair.getPublic().getEncoded()).toString()).build();",
            "        } else {",
            "            byte[] secret = legacyKey.getBytes(StandardCharsets.UTF_8);",
            "            jwk = new OctetSequenceKey.Builder(new SecretKeySpec(secret, \"HmacSHA256\"))",
            "                    .keyID(UUID.nameUUIDFromBytes(secret).toString()).algorithm(JWSAlgorithm.HS256).build();",
            "        }",
            "        return new ImmutableJWKSet<>(new JWKSet(jwk));",
            "    }",
            "",
            "    @Bean",
            "    public OAuth2TokenCustomizer<JwtEncodingContext> legacyTokenCustomizer() {",
            f"        boolean hmac = !({key['expr']}).trim().startsWith(\"-----BEGIN\");",
            "        return context -> {",
            "            if (hmac) {",
            "                context.getJwsHeader().algorithm(MacAlgorithm.HS256);",
            "            }",
            "            context.getClaims().claim(\"client_id\", context.getRegisteredClient().getClientId());",
            "        };",
            "    }"]
    else:
        if key["kind"] == "pem":
            out += ["    /** Same RSA key (PEM) the legacy JwtAccessTokenConverter signed with, so existing resource servers still verify tokens. */",
                "    @Bean",
                "    public JWKSource<SecurityContext> jwkSource() throws Exception {",
                f"        KeyPair keyPair = pemKeyPair(({key['expr']}).trim());"]
        elif key["kind"] == "keystore":
            out += ["    /** Same key pair the legacy server loaded from its keystore. */",
                "    @Bean",
                "    public JWKSource<SecurityContext> jwkSource() throws Exception {",
                "        KeyStore keyStore = KeyStore.getInstance(\"" + key.get("type", "JKS") + "\");",
                f"        try (InputStream in = new ClassPathResource({key['path']}).getInputStream()) {{",
                f"            keyStore.load(in, ({key['storepass']}).toCharArray());",
                "        }",
                f"        PrivateKey privateKey = (PrivateKey) keyStore.getKey({key['alias']}, ({key['keypass']}).toCharArray());",
                f"        KeyPair keyPair = new KeyPair(keyStore.getCertificate({key['alias']}).getPublicKey(), privateKey);"]
        else:
            out += ["    /** In-memory key pair, like the random key the legacy JwtAccessTokenConverter used when no signing key was set:",
                "     *  tokens become invalid on restart and differ per instance - load a persistent key if that matters. */",
                "    @Bean",
                "    public JWKSource<SecurityContext> jwkSource() throws Exception {",
                "        KeyPairGenerator generator = KeyPairGenerator.getInstance(\"RSA\");",
                "        generator.initialize(2048);",
                "        KeyPair keyPair = generator.generateKeyPair();"]
        kid = "UUID.randomUUID()" if key["kind"] == "rsa" else "UUID.nameUUIDFromBytes(keyPair.getPublic().getEncoded())"
        out += ["        RSAKey rsaKey = new RSAKey.Builder((RSAPublicKey) keyPair.getPublic()).privateKey((RSAPrivateKey) keyPair.getPrivate())",
            f"                .keyID({kid}.toString()).build();",
            "        return new ImmutableJWKSet<>(new JWKSet(rsaKey));",
            "    }",
            "",
            "    @Bean",
            "    public OAuth2TokenCustomizer<JwtEncodingContext> legacyTokenCustomizer() {",
            "        return context -> context.getClaims().claim(\"client_id\", context.getRegisteredClient().getClientId());",
            "    }"]
    out += ["",
        "    @Bean",
        "    public AuthorizationServerSettings authorizationServerSettings() {",
        "        return AuthorizationServerSettings.builder()",
        "                .tokenEndpoint(\"/oauth/token\")",
        "                .authorizationEndpoint(\"/oauth/authorize\")",
        "                .tokenIntrospectionEndpoint(\"/oauth/check_token\")",
        "                .tokenRevocationEndpoint(\"/oauth/revoke\")",
        "                .build();",
        "    }"]
    if key["kind"] in ("pem", "either"):
        out += PEM_KEY_PAIR_METHODS
    out += ["}", ""]
    return "\n".join(out)


# JwtAccessTokenConverter.setSigningKey accepted a PEM private key in PKCS#8 or PKCS#1 form; the JDK reads PKCS#8 only,
# so a PKCS#1 key is wrapped into a PKCS#8 PrivateKeyInfo first (DER: version 0, rsaEncryption, OCTET STRING).
PEM_KEY_PAIR_METHODS = [
    "",
    "    /** The PEM private key the legacy JwtAccessTokenConverter accepted: PKCS#8 (BEGIN PRIVATE KEY) or PKCS#1 (BEGIN RSA PRIVATE KEY). */",
    "    static KeyPair pemKeyPair(String pem) throws Exception {",
    "        byte[] key = Base64.getMimeDecoder().decode(pem.replace(\"\\\\n\", \"\\n\").replaceAll(\"-----[A-Z ]+-----\", \"\"));",
    "        if (pem.contains(\"BEGIN RSA PRIVATE KEY\")) {",
    "            byte[] rsaEncryption = {0x02, 0x01, 0x00, 0x30, 0x0d, 0x06, 0x09, 0x2a, (byte) 0x86, 0x48, (byte) 0x86, (byte) 0xf7, 0x0d,",
    "                    0x01, 0x01, 0x01, 0x05, 0x00};",
    "            byte[] octets = der(0x04, key);",
    "            byte[] info = Arrays.copyOf(rsaEncryption, rsaEncryption.length + octets.length);",
    "            System.arraycopy(octets, 0, info, rsaEncryption.length, octets.length);",
    "            key = der(0x30, info);",
    "        }",
    "        KeyFactory rsa = KeyFactory.getInstance(\"RSA\");",
    "        RSAPrivateCrtKey privateKey = (RSAPrivateCrtKey) rsa.generatePrivate(new PKCS8EncodedKeySpec(key));",
    "        return new KeyPair(rsa.generatePublic(new RSAPublicKeySpec(privateKey.getModulus(), privateKey.getPublicExponent())), privateKey);",
    "    }",
    "",
    "    /** DER tag-length-value. */",
    "    private static byte[] der(int tag, byte[] value) {",
    "        int n = value.length;",
    "        int lengthBytes = n < 0x80 ? 0 : n < 0x100 ? 1 : n < 0x10000 ? 2 : 3;",
    "        byte[] out = new byte[2 + lengthBytes + n];",
    "        out[0] = (byte) tag;",
    "        out[1] = (byte) (lengthBytes == 0 ? n : 0x80 | lengthBytes);",
    "        for (int i = 0; i < lengthBytes; i++) {",
    "            out[2 + i] = (byte) (n >>> (8 * (lengthBytes - 1 - i)));",
    "        }",
    "        System.arraycopy(value, 0, out, 2 + lengthBytes, n);",
    "        return out;",
    "    }"]


def _signing_key_kind(root: Path, text: str, expr: str) -> str:
    """'pem', 'hmac' or 'either' for JwtAccessTokenConverter.setSigningKey(expr): a key starting with -----BEGIN is an RSA
    private key, anything else an HMAC secret. A @Value field is resolved in the config files; 'either' when it cannot be."""
    if '"' in expr:
        return "pem" if "BEGIN" in expr else "hmac"
    m = re.fullmatch(r"(?:this\.)?(\w+)", expr.strip())
    vm = m and re.search(r"@Value\s*\(\s*\"\$\{([^}:]+)(?::([^}]*))?\}\"\s*\)\s*(?:private|protected|public)?\s*(?:final\s+)?String\s+"
                         + re.escape(m.group(1)) + r"\b", text)
    if not vm:
        return "either"
    values = [v for f in config_files(root, include_test=False) if (v := ConfigFile(f).get(vm.group(1))) is not None]
    if not values and vm.group(2) is not None:
        values = [vm.group(2)]
    if not values or any(re.search(r"\$\{", v) for v in values):
        return "either"  # set per environment (variable, vault, placeholder): decided at startup
    kinds = {"pem" if "BEGIN" in v else "hmac" for v in values}
    return kinds.pop() if len(kinds) == 1 else "either"


def cm_authorization_server(root: Path) -> tuple[list[str], list[str]]:
    """spring-security-oauth2 AuthorizationServerConfigurerAdapter -> Spring Authorization Server configuration."""
    changes, todo = [], []
    srcs = list(java_sources(root, main_only=True))
    for p in srcs:
        t = read(p) or ""
        if "AuthorizationServerConfigurerAdapter" not in t:
            continue
        where = rel(p, root)
        pkg = (re.search(r"^\s*package\s+([\w.]+)\s*;", t, re.M) or [None, ""])[1]
        cls = re.search(r"\bclass\s+(\w+)", t).group(1)
        m = re.search(r"void\s+configure\s*\(\s*(?:final\s+)?ClientDetailsServiceConfigurer\s+(\w+)\s*\)[^{]*\{", t)
        body = t[m.end():balanced(t, m.end() - 1, "{", "}")] if m else ""
        clients = _legacy_clients(body)
        if clients is None:
            todo.append(f"{where}: clients are not configured with clients.inMemory() (JDBC/custom ClientDetailsService) - "
                        f"create a JdbcRegisteredClientRepository with the Spring Authorization Server schema and migrate the rows")
            continue
        # signing key
        key = {"kind": "rsa"}
        sk = re.search(r"\.setSigningKey\s*\(\s*([^;]+?)\s*\)\s*;", t)
        ks = re.search(r"new\s+KeyStoreKeyFactory\s*\(\s*new\s+ClassPathResource\s*\(\s*(\"[^\"]+\")\s*\)\s*,\s*(.+?)\.toCharArray\(\)\s*\)\s*"
                       r"\.getKeyPair\s*\(\s*(\"[^\"]+\")\s*(?:,\s*(.+?)\.toCharArray\(\))?\s*\)", t, re.S)
        if ks:
            key = {"kind": "keystore", "path": ks.group(1), "storepass": ks.group(2), "alias": ks.group(3), "keypass": ks.group(4) or ks.group(2),
                   "type": "PKCS12" if ks.group(1).lower().endswith((".p12", ".pfx")) else "JKS"}
        elif sk:
            key = {"kind": _signing_key_kind(root, t, sk.group(1)), "expr": sk.group(1)}
        elif re.search(r"\.setKeyPair\s*\(", t):
            todo.append(f"{where}: setKeyPair(...) with a key pair not loaded by KeyStoreKeyFactory - build the RSAKey in the generated "
                        f"jwkSource() from that same KeyPair (an in-memory key is used for now)")
        opaque = "JwtAccessTokenConverter" not in t
        fields = [f.group(0) for f in re.finditer(r"@Value\s*\(\s*\"[^\"]*\"\s*\)\s*(?:private|protected|public)?\s*[\w.<>]+\s+\w+\s*;", t)]
        encoder = any(re.search(r"\bPasswordEncoder\s+\w+\s*\(", read(x) or "") for x in srcs) and any(
            c["secret"] and ".encode(" in c["secret"] for c in clients)
        others = [x for x in srcs if x != p and re.search(r"WebSecurityConfigurerAdapter|SecurityFilterChain", read(x) or "")]
        if re.search(r"\.authenticationManager\s*\(", t):
            todo.append(f"{where}: endpoints.authenticationManager(...) only served the password grant, which Spring Authorization Server does not support")
        if re.search(r"JdbcTokenStore|RedisTokenStore|JdbcAuthorizationCodeServices|JdbcApprovalStore", t):
            todo.append(f"{where}: persistent token/approval store - use JdbcOAuth2AuthorizationService / JdbcOAuth2AuthorizationConsentService")
        if re.search(r"TokenEnhancer", t):
            todo.append(f"{where}: TokenEnhancer - move the extra claims into the generated legacyTokenCustomizer bean")
        client_src = [_sas_client(c, encoder, todo, where, opaque) for c in clients]
        write_file(p, _sas_class(pkg, cls, fields, client_src, key, encoder, default_chain=not others))
        kept = {"hmac": "HMAC key kept", "keystore": "keystore key kept", "pem": "PEM RSA key kept",
                "either": "signing key kept (RSA if it is PEM, else HMAC - decided at startup like JwtAccessTokenConverter)",
                }.get(key["kind"], "in-memory RSA key like the legacy random key")
        changes.append(f"{where}: @EnableAuthorizationServer -> Spring Authorization Server ({len(clients)} client(s), {kept}, "
                       f"legacy /oauth/* endpoint paths kept)")
        todo.append(f"{where}: /oauth/check_token now answers RFC 7662 introspection (active/scope/client_id), not the legacy check_token format")
        for bf in build_files(root):
            bt = read(bf) or ""
            if not any(LEGACY_OAUTH_DEP(g, a) for _, _, g, a in pom_dependency_blocks(bt)) and "spring-security-oauth2" not in bt:
                continue
            new, removed = build_remove_deps(bf, bt, LEGACY_OAUTH_DEP)
            # explicit version: the Boot 2.7 BOM does not manage it yet; fix_temporary_versions drops it after the 3.5 recipes
            new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-oauth2-authorization-server", version=boot_version_for("3.5"))
            if write_if_changed(bf, bt, new):
                changes.append(f"{rel(bf, root)}: {', '.join(removed) or 'legacy oauth2'} -> spring-boot-starter-oauth2-authorization-server")
    return changes, todo


TEMP_VERSIONED = ("spring-boot-starter-oauth2-authorization-server", "spring-cloud-starter-gateway-server-webmvc")


def fix_temporary_versions(root: Path) -> list[str]:
    """Codemods pin a version on starters that the Boot 2.7 / Cloud 2021 BOMs do not know; once the BOMs manage them, drop it."""
    changes = []
    for bf in build_files(root):
        t = read(bf) or ""
        new = t
        for art in TEMP_VERSIONED:
            if bf.name == "pom.xml":
                new = re.sub(r"(<artifactId>" + art + r"</artifactId>\s*)<version>[^<]*</version>\s*", r"\1", new)
            else:
                new = re.sub(r"(['\"][\w.\-]+:" + art + r"):[\w.\-]+(['\"])", r"\1\2", new)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: dropped temporary versions now managed by the Boot/Cloud BOMs")
    return changes


# ---- OpenJPA API / annotations / properties in code / enhancer agent --------------------------------
OPENJPA_TYPE_MAP = {
    "OpenJPAEntityManager": "org.hibernate.Session", "OpenJPAEntityManagerSPI": "org.hibernate.Session",
    "OpenJPAEntityManagerFactory": "org.hibernate.SessionFactory", "OpenJPAEntityManagerFactorySPI": "org.hibernate.SessionFactory",
    "OpenJPAQuery": "org.hibernate.query.Query", "OpenJPAQuerySPI": "org.hibernate.query.Query",
}
# OpenJPA-only methods -> Hibernate Session equivalents (receiver is a variable of a converted type)
# getObjectId works on detached instances in OpenJPA; Session.getIdentifier does not, PersistenceUnitUtil does.
OPENJPA_METHOD_MAP = {"getObjectId": "getEntityManagerFactory().getPersistenceUnitUtil().getIdentifier", "evictAll": "clear"}
OPENJPA_BULK = {"persistAll": "persist", "removeAll": "remove", "detachAll": "detach", "refreshAll": "refresh", "evictAll": "evict"}


def _is_openjpa(text: str, simple: str) -> bool:
    return re.search(r"import\s+org\.apache\.openjpa\.[\w.]*\b" + simple + r"\s*;|import\s+org\.apache\.openjpa\.persistence(?:\.jdbc)?\.\*\s*;|@org\.apache\.openjpa\.[\w.]*" + simple + r"\b", text) is not None


def _fetch_plan_to_load_graph(text: str) -> tuple[str, int]:
    """q.getFetchPlan().addFetchGroup("g"); on a query -> q.setHint("javax.persistence.loadgraph", em.getEntityGraph("g"));
    OpenJPA adds a fetch group to the default fetch group - the semantics of a JPA load graph (the attributes of the graph
    are loaded eagerly, everything else as mapped). The converted @FetchGroup has the same name as @NamedEntityGraph."""
    mask = java_code_mask(text)
    pkg = persistence_pkg(text)
    out, pos, n = [], 0, 0
    for m in re.finditer(r"(?m)^([ \t]*)([\w$]+)(?:\s*\.\s*unwrap\s*\([^;()]*\))?\s*\.\s*getFetchPlan\s*\(\s*\)\s*\.\s*"
                         r"addFetchGroups?\s*\(([^();]*)\)\s*;", mask):
        recv = m.group(2)
        if not re.fullmatch(r'\s*"[^"\\]+"\s*', text[m.start(3):m.end(3)]):
            continue                                   # several groups / a variable: no single named graph
        before = mask[:m.start()]
        decl = _declared_type(before, recv) or ""
        init = re.search(rf"\b{re.escape(recv)}\s*=\s*(?:\([^)]*\)\s*)?([\w$]+)\s*\.\s*create(?:Named|Native)?Query\s*\(", before)
        if not (re.search(r"(?:^|\.)(?:Typed)?Query\b|OpenJPAQuery", decl) or init):
            continue                                   # an EntityManager-wide fetch plan: no JPA equivalent per call
        em = init.group(1) if init else None
        if not em:
            ems = set(re.findall(r"\bEntityManager\s+([\w$]+)\s*[;=,)]", mask))
            em = next(iter(ems)) if len(ems) == 1 else None
        if not em:
            continue
        group = text[m.start(3):m.end(3)].strip()
        out.append(text[pos:m.start()] + f'{m.group(1)}{recv}.setHint("{pkg}.loadgraph", {em}.getEntityGraph({group}));')
        pos = m.end()
        n += 1
    return "".join(out) + text[pos:], n


_FETCH_PLAN_SETTERS = {                  # q.getFetchPlan().setX(arg); -> the same setting on the JPA query
    "setFetchBatchSize": '{q}.setHint("org.hibernate.fetchSize", {arg});',
    "setQueryTimeout": '{q}.setHint("{pkg}.query.timeout", {arg});',
    "setLockTimeout": '{q}.setHint("{pkg}.lock.timeout", {arg});',
    "setReadLockMode": "{q}.setLockMode({arg});",
}


def _fetch_groups(root: Path) -> dict[str, set]:
    """entity simple name -> the fetch group / entity graph names it declares."""
    out: dict[str, set] = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:FetchGroup|NamedEntityGraph)\b", t):
            continue
        for a, name, start in _annotated_classes(java_code_mask(t)):
            head = t[start:start + len(a)]
            out[name] = {unquote_java(ann_attr(args, "name")) for ann in ("FetchGroup", "NamedEntityGraph")
                         for _, _, args in annotation_spans(head, ann)}
    return out


def _fetch_plan_settings(text: str, groups: dict[str, set]) -> tuple[str, int]:
    """Fetch plan settings of a query -> query hints / lock mode; a fetch group added to the EntityManager's fetch plan ->
    a load graph on the find() calls after it in the same block (only when nothing else there loads through the
    EntityManager, and the entity found declares that group)."""
    mask, pkg = java_code_mask(text), persistence_pkg(text)
    edits, n = [], 0
    for m in re.finditer(r"(?m)^[ \t]*([\w$]+)(?:\s*\.\s*unwrap\s*\([^;()]*\))?\s*\.\s*getFetchPlan\s*\(\s*\)\s*\.\s*(\w+)\s*\(([^;]*)\)\s*;", mask):
        recv, op, before = m.group(1), m.group(2), mask[:m.start()]
        s, arg = m.start(1), text[m.start(3):m.end(3)].strip()
        decl = _declared_type(before, recv) or ""
        is_query = re.search(r"(?:^|\.)(?:Typed)?Query\b|OpenJPAQuery", decl) or re.search(
            rf"\b{re.escape(recv)}\s*=\s*[^;=]*\.\s*create(?:Named|Native)?Query\s*\(", before)
        if op in _FETCH_PLAN_SETTERS and is_query and arg and ")." not in m.group(3).replace(" ", ""):
            edits.append((s, m.end(), _FETCH_PLAN_SETTERS[op].format(q=recv, arg=arg, pkg=pkg)))
            n += 1
        elif op == "addFetchGroup" and not is_query and re.fullmatch(r'"[^"\\]+"', arg):
            depth, end = 0, m.end()
            while end < len(mask) and depth >= 0:
                depth += (mask[end] == "{") - (mask[end] == "}")
                end += 1
            rest = mask[m.end():end]
            # everything that loads through an EntityManager there: only find(X.class, id) can take the graph
            finds = [f for f in re.finditer(r"\b([\w$]+)\s*\.\s*find\s*\(\s*([\w.]+)\s*\.\s*class\s*,", rest)]
            if not finds or re.search(r"\.\s*create(?:Named|Native)?Query\s*\(|getFetchPlan", rest):
                continue
            calls = []
            for f in finds:
                e = balanced(text, m.end() + rest.index("(", f.start()))
                inner = text[m.end() + f.end():e] if e != -1 else ""
                if e == -1 or len(split_top_level(inner)) != 1 or unquote_java(arg) not in groups.get(f.group(2).rsplit(".", 1)[-1], ()):
                    calls = []
                    break
                calls.append((e, e, f', Collections.singletonMap("{pkg}.loadgraph", {f.group(1)}.getEntityGraph({arg}))'))
            if calls:
                ls, le = text.rfind("\n", 0, s) + 1, text.find("\n", m.end())
                edits += calls + [(ls, le + 1, "") if le != -1 and not text[m.end():le].strip() else (s, m.end(), "")]
                n += 1
    for a, b, rep in sorted(edits, reverse=True):
        text = text[:a] + rep + text[b:]
    if any("Collections.singletonMap" in rep for _, _, rep in edits):
        text = add_import(text, "java.util.Collections")
    return text, n


def cm_openjpa_api(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    groups: dict[str, set] | None = None
    for p in java_sources(root):
        t = read(p) or ""
        if "org.apache.openjpa" not in t:
            continue
        new = t
        vars_: dict[str, str] = {}
        for oj, hib in OPENJPA_TYPE_MAP.items():
            for m in re.finditer(r"\b" + oj + r"\b(?:<[^>]*>)?\s+(\w+)\s*[=;,)]", new):
                vars_[m.group(1)] = hib
        # X v = OpenJPAPersistence.cast(expr)  ->  X v = expr.unwrap(X.class)
        def cast_sub(m):
            decl_type, var = m.group(1), m.group(2)
            k = m.end() - 1
            e = balanced(new_holder[0], k)
            arg = new_holder[0][k + 1:e].strip()
            hib = OPENJPA_TYPE_MAP.get(re.sub(r"<.*", "", decl_type), "org.hibernate.Session")
            simple = hib.rsplit(".", 1)[-1]
            return f"{simple} {var} = {arg}.unwrap({simple}.class)", e + 1
        new_holder = [new]
        out, pos = [], 0
        for m in re.finditer(r"\b(OpenJPA\w+(?:<[^>]*>)?)\s+(\w+)\s*=\s*OpenJPAPersistence\.cast\s*\(", new):
            rep, end = cast_sub(m)
            out.append(new[pos:m.start()] + rep)
            pos = end
        new = "".join(out) + new[pos:]
        # inline OpenJPAPersistence.cast(em).foo(...)
        def inline_sub(text):
            res, pos = [], 0
            for m in re.finditer(r"OpenJPAPersistence\.cast\s*\(", text):
                if m.start() < pos:
                    continue
                k = m.end() - 1
                e = balanced(text, k)
                arg = text[k + 1:e].strip()
                decl = re.search(r"\b(EntityManagerFactory|TypedQuery|Query|EntityManager)(?:<[^>]*>)?\s+" + re.escape(arg) + r"\b", text)
                kind = decl.group(1) if decl else "EntityManager"
                hib = {"EntityManagerFactory": "SessionFactory", "Query": "org.hibernate.query.Query", "TypedQuery": "org.hibernate.query.Query"}.get(kind, "Session")
                res.append(text[pos:m.start()] + f"{arg}.unwrap({hib}.class)")
                pos = e + 1
            return "".join(res) + text[pos:]
        new = inline_sub(new)
        for var in vars_:
            for oj, hib in OPENJPA_METHOD_MAP.items():
                new = re.sub(r"\b" + re.escape(var) + r"\." + oj + r"\(", f"{var}.{hib}(", new)
            for oj, hib in OPENJPA_BULK.items():
                def bulk(m, hib=hib, var=var):
                    k = m.end() - 1
                    e = balanced(new_b[0], k)
                    return None if e == -1 else (f"{new_b[0][k + 1:e].strip()}.forEach({var}::{hib})", e + 1)
                new_b = [new]
                res, pos = [], 0
                for m in re.finditer(r"\b" + re.escape(var) + r"\." + oj + r"\s*\((?=\s*\w)", new):
                    r = bulk(m)
                    if r and m.start() >= pos:
                        res.append(new[pos:m.start()] + r[0]); pos = r[1]
                new = "".join(res) + new[pos:]
        for oj, hib in sorted(OPENJPA_TYPE_MAP.items(), key=lambda kv: -len(kv[0])):
            simple = hib.rsplit(".", 1)[-1]
            if re.search(r"\b" + oj + r"\b", re.sub(r"^\s*import.*$", "", new, flags=re.M)):
                q = simple if hib != "org.hibernate.query.Query" or not re.search(r"import\s+(?:javax|jakarta)\.persistence\.Query\s*;", new) else hib
                new = re.sub(r"\b" + oj + r"\b(?!\s*;)", q, re.sub(r"^\s*import\s+org\.apache\.openjpa\.persistence\." + oj + r"\s*;\s*\n", "", new, flags=re.M))
                if q == simple:
                    new = add_import(new, hib)
        for simple in ("Session", "SessionFactory"):
            if re.search(r"\b" + simple + r"\.class\b", new):
                new = add_import(new, "org.hibernate." + simple)
        if "org.hibernate.query.Query.class" not in new and re.search(r"(?<![\w.])Query\.class", new) and "import org.hibernate.query.Query;" not in new \
                and not re.search(r"import\s+(?:javax|jakarta)\.persistence\.Query\s*;", new):
            new = add_import(new, "org.hibernate.query.Query")
        new = remove_import(new, r"org\.apache\.openjpa\.persistence\.OpenJPAPersistence")
        new, n_fp = _fetch_plan_to_load_graph(new)
        n_fs = 0
        if "getFetchPlan" in new:
            groups = groups if groups is not None else _fetch_groups(root)
            new, n_fs = _fetch_plan_settings(new, groups)
        # OpenJPA imports, and Hibernate imports added above whose only use was rewritten away (e.g. by the fetch plan)
        added = set(java_imports(new)) - set(java_imports(t))
        new = drop_unused_imports(new, [i for i in java_imports(new)
                                        if i.startswith("org.apache.openjpa.") or (i in added and i.startswith("org.hibernate."))])
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: OpenJPA EntityManager/Query/Factory API -> Hibernate Session/Query/SessionFactory (unwrap)"
                           + (f"; {n_fp} query fetch group(s) -> load graph hint (the @FetchGroup is a @NamedEntityGraph now)" if n_fp else "")
                           + (f"; {n_fs} fetch plan setting(s) -> query hint, lock mode or load graph of find()" if n_fs else ""))
        rest = re.findall(r"\b(OpenJPA\w+|FetchPlan|JDBCFetchPlan|FetchConfiguration)\b|\b(getFetchPlan)\s*\(",
                          re.sub(r"^\s*import.*$", "", java_code_mask(new), flags=re.M))
        rest = [a or b for a, b in rest]
        if rest:
            todo.append(f"{rel(p, root)}: OpenJPA API left without a mechanical equivalent: {', '.join(sorted(set(rest)))} "
                        f"(an EntityManager-wide fetch plan or several groups: pass an EntityGraph as `jakarta.persistence.loadgraph` hint "
                        f"to the find()/queries that need it)")
    return changes, todo


def field_after(text: str, pos: int):
    """The field or getter declared after pos: (type, name, start, end)."""
    rest = text[pos:]
    j = 0
    while True:
        m = re.match(r"\s*@[\w.]+", rest[j:])
        if not m:
            break
        j += m.end()
        k = j
        while k < len(rest) and rest[k] in " \t":
            k += 1
        if k < len(rest) and rest[k] == "(":
            e = balanced(rest, k)
            if e == -1:         # unbalanced to the end of the file: no field here (and no endless re-scan from 0)
                return None
            j = e + 1
    m = re.match(r"\s*((?:(?:private|protected|public|static|final|transient|volatile)\s+)*)([\w.]+(?:\s*<[^;=(){}]*>)?(?:\[\])*)\s+(\w+)\s*(=|;|\()", rest[j:])
    if not m:
        return None
    return m.group(2).strip(), m.group(3), pos + j + m.start(1), pos + j + m.end()


def _field_block(text: str, s: int):
    """(block_start, field) for the annotation at s: block_start is the first line of the annotation block above the field."""
    a = text.rfind("\n", 0, s) + 1
    while a > 1:
        ps = text.rfind("\n", 0, a - 1) + 1
        prev = text[ps:a - 1].strip()
        if prev.startswith("@") and not prev.endswith((";", "{", "}")):
            a = ps
        else:
            break
    return a, field_after(text, a)


def _cut(blk: str, s: int, e: int) -> str:
    ls = blk.rfind("\n", 0, s) + 1
    le = blk.find("\n", e)
    if blk[ls:s].strip() == "" and (le == -1 or blk[e:le].strip() == ""):
        return blk[:ls] + (blk[le + 1:] if le != -1 else "")
    return blk[:s] + blk[e:].lstrip(" ")


def _add_ann_attr(text: str, s: int, e: int, args: str | None, attr: str) -> str:
    """Add attr (e.g. 'updatable = false') to the annotation at text[s:e]."""
    name = re.match(r"@[\w.]+", text[s:e]).group(0)
    if args is None or not args.strip():
        return text[:s] + f"{name}({attr})" + text[e:]
    a = args.strip()
    if "=" not in a.split(",")[0]:
        a = "value = " + a
    return text[:s] + f"{name}({a}, {attr})" + text[e:]


def _converter_class(name: str, ftype: str, ext: str, fac: str | None, owner: str) -> str:
    to_db = f"value.{ext}()" if "." not in ext else f"{ext}(value)"
    if fac:
        to_attr = f"{fac}(dbData)" if "." in fac else f"{owner}.{fac}(dbData)"
    else:
        to_attr = f"new {ftype}(dbData)"
    return (f"\n    /** Added by spring-migrate: replaces OpenJPA @Externalizer(\"{ext}\")" + (f"/@Factory(\"{fac}\")" if fac else "") + ". */\n"
            f"    @Converter\n    public static class {name} implements AttributeConverter<{ftype}, String> {{\n"
            f"        @Override\n        public String convertToDatabaseColumn({ftype} value) {{\n"
            f"            return value == null ? null : String.valueOf({to_db});\n        }}\n\n"
            f"        @Override\n        public {ftype} convertToEntityAttribute(String dbData) {{\n"
            f"            if (dbData == null) {{\n                return null;\n            }}\n"
            f"            try {{\n                return {to_attr};\n            }} catch (Exception e) {{\n"
            f"                throw new IllegalArgumentException(\"Cannot convert '\" + dbData + \"' to {ftype}\", e);\n            }}\n        }}\n    }}\n")


_JPA_FIELD_MAPPINGS = ("Basic", "Embedded", "EmbeddedId", "ElementCollection", "ManyToOne", "OneToOne", "OneToMany", "ManyToMany", "Transient")


def _persistent_mapping(root: Path, ann: str, args: str | None, ftype: str, owner: str, kinds: dict) -> tuple[str, list[str]] | None:
    """The JPA mapping of an OpenJPA @Persistent/@PersistentCollection/@PersistentMap field and its imports (checked against
    the tables OpenJPA 3.2 creates): a plain @Persistent on an entity is a foreign key without unique constraint, collections
    of entities use a join table unless mappedBy is set."""
    def pick(*keys):
        return {k: v for k in keys if (v := ann_attr(args, k)) is not None}

    def build(name, attrs, imports=()):
        return ("@" + name + ("(" + ", ".join(f"{k} = {v}" for k, v in attrs.items()) + ")" if attrs else ""), [name, *imports])
    simple = re.sub(r"<.*", "", ftype, flags=re.S).strip().rsplit(".", 1)[-1]
    if ann == "Persistent":
        if re.fullmatch(r"\w*(?:Collection|List|Set|Map)", simple) or ftype.endswith("[]") and kinds.get(simple.rstrip("[]")):
            return None
        kind = kinds.get(simple)
        if kind == "embeddable":
            return build("Embedded", {})
        if ann_attr(args, "embedded") == "true":
            return None                                        # an embedded entity: JPA has no such mapping
        if kind == "entity":
            attrs = pick("mappedBy", "optional", "fetch", "cascade")
            return build("OneToOne" if "mappedBy" in attrs else "ManyToOne", attrs)
        return build("Basic", pick("fetch", "optional"))
    gen = _generic_args(ftype)
    et = ann_attr(args, "elementType")
    elem = gen[-1] if gen else (et.replace(".class", "").rsplit(".", 1)[-1] if et else None)
    if elem is None or elem == "?":
        return None
    attrs = pick("mappedBy", "fetch")
    if not gen:
        attrs["targetEntity" if kinds.get(elem) == "entity" else "targetClass"] = et
    cascade = ann_attr(args, "elementCascade")
    if kinds.get(elem) != "entity":
        attrs.pop("mappedBy", None)
        return build("ElementCollection", attrs)
    if ann_attr(args, "elementEmbedded") == "true" or ann_attr(args, "keyCascade"):
        return None
    if cascade:
        attrs["cascade"] = cascade
    if "mappedBy" not in attrs:
        return build("ManyToMany", attrs)
    back = EntityModel(root).field(elem, unquote_java(attrs["mappedBy"]) or "")
    return build("ManyToMany" if back and _COLLECTION_RX.match(back[0]) else "OneToMany", attrs)


def cm_openjpa_annotations(root: Path) -> tuple[list[str], list[str]]:
    changes, todo = [], []
    kinds: dict | None = None
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if "org.apache.openjpa" not in t:
            continue
        new, pkg, what = t, persistence_pkg(t), []
        owner = (re.search(r"\bclass\s+(\w+)", t) or [None, p.stem])[1]

        pending_imports: list[str] = []

        def imp(*names):  # deferred: adding an import mid-edit would shift the offsets being worked on
            pending_imports.extend(n for n in names if n not in pending_imports)
        # @DataCache
        if _is_openjpa(new, "DataCache"):
            for s, e, args in sorted(annotation_spans(new, "DataCache"), reverse=True):
                off = re.search(r"enabled\s*=\s*false", args or "")
                new = new[:s] + ("@Cacheable(false)" if off else "@Cacheable") + new[e:]
                imp("Cacheable")
                what.append("@DataCache -> @Cacheable")
                if args and re.search(r"timeout|name", args):
                    todo.append(f"{rel(p, root)}: @DataCache({args}) - configure expiry/region in your Hibernate L2 cache provider")
        # @FetchGroup(s) -> @NamedEntityGraph(s)
        if _is_openjpa(new, "FetchGroup") or _is_openjpa(new, "FetchGroups"):
            for s, e, args in sorted(annotation_spans(new, "FetchGroup"), reverse=True):
                gname = ann_attr(args, "name") or '""'
                attrs = re.findall(r"@(?:[\w.]+\.)?FetchAttribute\s*\(\s*(?:name\s*=\s*)?(\"[^\"]+\")", args or "")
                nodes = ", ".join(f"@NamedAttributeNode({a})" for a in attrs)
                new = new[:s] + f"@NamedEntityGraph(name = {gname}, attributeNodes = {{{nodes}}})" + new[e:]
            new = re.sub(r"@(?:org\.apache\.openjpa\.persistence\.)?FetchGroups\b", "@NamedEntityGraphs", new)
            imp("NamedEntityGraph", "NamedAttributeNode")
            if "@NamedEntityGraphs" in new:
                imp("NamedEntityGraphs")
            what.append("@FetchGroup -> @NamedEntityGraph")
        # field-level annotations: one at a time, re-scanning after each edit
        order = ["Externalizer", "Factory", "Persistent", "PersistentCollection", "PersistentMap", "ReadOnly", "Index",
                 "ForeignKey", "Dependent", "ElementDependent", "KeyDependent"]
        indexes, converters = [], []
        for n in [x for x in order if _is_openjpa(t, x)]:
            guard = 0
            while guard < 500:
                guard += 1
                spans = list(annotation_spans(new, n))
                if not spans:
                    break
                s0, e0, args = spans[-1]
                a, fld = _field_block(new, s0)
                if not fld:
                    new = new[:s0] + new[e0:]  # not on a field: drop it, reported below
                    todo.append(f"{rel(p, root)}: OpenJPA @{n} not on a field was removed - review")
                    continue
                ftype, fname, fs, _ = fld
                blk, s1, e1 = new[a:fs], s0 - a, e0 - a
                if n in ("Persistent", "PersistentCollection", "PersistentMap"):
                    kinds = kinds if kinds is not None else _persistent_kinds(root)
                    mapped = _persistent_mapping(root, n, args, ftype, owner, kinds)
                    if not mapped:
                        todo.append(f"{rel(p, root)}: @{n}({args or ''}) on {fname} ({ftype}) - map it with JPA annotations by hand")
                        mapped = ("@Basic", ["Basic"])
                    if any(True for k in _JPA_FIELD_MAPPINGS for _ in annotation_spans(blk, k)):
                        blk = _cut(blk, s1, e1)            # mapped by JPA next to it
                    else:
                        blk = blk[:s1] + mapped[0] + blk[e1:]
                        imp(*mapped[1])
                        what.append(f"@{n} -> {mapped[0].split('(')[0]}")
                elif n == "ReadOnly":
                    if args and "RESTRICT" in args:
                        todo.append(f"{rel(p, root)}: @ReadOnly(RESTRICT) on {fname} threw on update; Hibernate silently skips the column")
                    blk = _cut(blk, s1, e1)
                    col = next(annotation_spans(blk, "Column"), None)
                    if col and "updatable" not in (col[2] or ""):
                        blk = _add_ann_attr(blk, col[0], col[1], col[2], "updatable = false")
                    elif not col:
                        ind = re.match(r"[ \t]*", new[a:]).group(0)
                        blk = blk + f"@Column(updatable = false)\n{ind}" if blk.endswith(ind) else blk + "@Column(updatable = false) "
                    imp("Column")
                elif n == "Index":
                    col = next(annotation_spans(blk, "Column"), None)
                    cname = unquote_java(ann_attr(col[2], "name")) if col else None
                    iname, uniq = ann_attr(args, "name"), ann_attr(args, "unique")
                    indexes.append("@Index(" + (f"name = {iname}, " if iname else "") + f'columnList = "{cname or fname}"' + (f", unique = {uniq}" if uniq else "") + ")")
                    blk = _cut(blk, s1, e1)
                elif n == "ForeignKey":
                    blk = _cut(blk, s1, e1)
                    todo.append(f"{rel(p, root)}: OpenJPA @ForeignKey on {fname} removed (Hibernate creates FKs by default; name it with @JoinColumn(foreignKey=...))")
                elif n in ("Dependent", "ElementDependent", "KeyDependent"):
                    blk = _cut(blk, s1, e1)
                    ra = next((x for k in ("OneToMany", "OneToOne") for x in annotation_spans(blk, k)), None)
                    rbk = next(((k, x) for k in ("ManyToOne", "ManyToMany") for x in annotation_spans(blk, k)), None)
                    rb = rbk[1] if rbk else None
                    if ra and "orphanRemoval" not in (ra[2] or ""):
                        blk = _add_ann_attr(blk, ra[0], ra[1], ra[2], "orphanRemoval = true")
                    elif rb:
                        # JPA has no orphanRemoval here: deleting the owner deletes the target (as with @Dependent);
                        # replacing the reference no longer does
                        cas = ann_attr(rb[2], "cascade")
                        if not cas:
                            blk = _add_ann_attr(blk, rb[0], rb[1], rb[2], "cascade = CascadeType.REMOVE")
                        elif not re.search(r"\b(?:ALL|REMOVE)\b", cas):
                            items = [x.strip() for x in cas.strip().strip("{}").split(",") if x.strip()]
                            new_cas = "{" + ", ".join(items + ["CascadeType.REMOVE"]) + "}"
                            ann = blk[rb[0]:rb[1]]
                            blk = blk[:rb[0]] + re.sub(r"cascade\s*=\s*" + re.escape(cas.strip()), "cascade = " + new_cas, ann, count=1) + blk[rb[1]:]
                        imp("CascadeType")
                        what.append(f"@{n} on a {rbk[0]} -> cascade REMOVE")
                    elif not ra and not any(True for k in ("ElementCollection",) for _ in annotation_spans(blk, k)):
                        todo.append(f"{rel(p, root)}: @{n} on {fname} - add cascade = CascadeType.REMOVE by hand")
                elif n == "Externalizer":
                    ext = unquote_java(ann_attr(args, "value")) or "toString"
                    fac = None
                    fa = next(annotation_spans(blk, "Factory"), None) if _is_openjpa(t, "Factory") else None
                    if fa:
                        fac = unquote_java(ann_attr(fa[2], "value"))
                    cname = fname[0].upper() + fname[1:] + "Converter"
                    converters.append(_converter_class(cname, ftype, ext, fac, owner))
                    blk = blk[:s1] + f"@Convert(converter = {owner}.{cname}.class)" + blk[e1:]
                    if fa:
                        fa = next(annotation_spans(blk, "Factory"))
                        blk = _cut(blk, fa[0], fa[1])
                    imp("Convert", "Converter", "AttributeConverter")
                elif n == "Factory":
                    todo.append(f"{rel(p, root)}: @Factory without @Externalizer on {fname} - write an AttributeConverter")
                    blk = _cut(blk, s1, e1)
                new = new[:a] + blk + new[fs:]
                what.append(f"@{n}")
        if indexes:
            tab = next(annotation_spans(new, "Table"), None)
            idx = ", ".join(indexes)
            if tab and "indexes" not in (tab[2] or ""):
                new = _add_ann_attr(new, tab[0], tab[1], tab[2], f"indexes = {{{idx}}}")
            elif not tab:
                cm = re.search(r"^([ \t]*)(?:public\s+|abstract\s+|final\s+)*class\s+" + owner + r"\b", new, re.M)
                new = new[:cm.start()] + f"{cm.group(1)}@Table(indexes = {{{idx}}})\n" + new[cm.start():]
            imp("Table", "Index")
        if converters:
            last = new.rstrip().rfind("}")
            new = new[:last].rstrip("\n") + "\n" + "".join(converters) + new[last:]
        new = remove_import(new, r"org\.apache\.openjpa\.persistence\.(?:jdbc\.)?(?:" + "|".join(
            ["DataCache", "FetchGroups?", "FetchAttribute", "Externalizer", "Factory", "Persistent", "PersistentCollection",
             "PersistentMap", "ReadOnly", "UpdateAction", "Index", "ForeignKey", "Dependent", "ElementDependent", "KeyDependent"]) + ")")
        for n in pending_imports:
            new = add_import(new, f"{pkg}.{n}")
        new = drop_unused_imports(new, [i for i in java_imports(new) if i.startswith("org.apache.openjpa.")])
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: OpenJPA annotations -> JPA/Hibernate ({', '.join(sorted(set(what)))})")
    return changes, todo


# ---- names and generators OpenJPA gave by default ------------------------------------------------------------------------
# Compared on OpenJPA 3.2.2 and Hibernate 5.6/6.6 with the same entities without explicit names: most defaults agree (the
# JPA specification sets them), these do not - Hibernate then reads tables and columns the database does not have.
_DB_HINTS = (("postgres", r"jdbc:postgresql:|PostgresDictionary|DBDictionary\W+postgres"), ("oracle", r"jdbc:oracle:|OracleDictionary|DBDictionary\W+oracle"),
             ("mysql", r"jdbc:(?:mysql|mariadb):|(?:MySQL|MariaDB)Dictionary|DBDictionary\W+m(?:ysql|ariadb)"),
             ("sqlserver", r"jdbc:(?:sqlserver|jtds):|SQLServerDictionary"), ("derby", r"jdbc:derby:|DerbyDictionary"),
             ("hsql", r"jdbc:hsqldb:|HSQLDictionary"), ("h2", r"jdbc:h2:|H2Dictionary"))


def _openjpa_database(root: Path) -> str | None:
    """The database the application runs on ('db2', 'oracle', ...): a test or development H2 only counts when nothing
    else is configured."""
    if _uses_db2(root):
        return "db2"
    text = "\n".join(read(p) or "" for p in walk(root)
                     if p.suffix in (".properties", ".yml", ".yaml", ".xml", ".java", ".env", ".conf") and "/src/test/" not in p.as_posix())
    return next((db for db, rx in _DB_HINTS if re.search(rx, text, re.I)), None)


def _persistent_kinds(root: Path) -> dict[str, str]:
    """simple class name -> 'entity' | 'embeddable' | 'mapped' for the project's persistent classes."""
    kinds = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|Embeddable|MappedSuperclass)\b", t):
            continue
        mask = java_code_mask(t)
        for a, name, _ in _annotated_classes(mask):
            kind = ("entity" if re.search(r"@(?:[\w.]+\.)?Entity\b", a) else "embeddable" if re.search(r"@(?:[\w.]+\.)?Embeddable\b", a)
                    else "mapped" if re.search(r"@(?:[\w.]+\.)?MappedSuperclass\b", a) else None)
            if kind:
                kinds[name] = kind
    return kinds


def _annotated_classes(mask: str):
    """(annotations and modifiers, name, start of that block) of every class of a masked source."""
    for m in re.finditer(r"\bclass\s+(\w+)", mask):
        start = max(mask.rfind(c, 0, m.start()) for c in ";{}") + 1
        # braces of annotation arguments ({@Index(..), ..}) belong to the block
        while start and mask[start - 1] in "{}" and (o := _open_paren_around(mask, start - 1)) is not None:
            start = max(mask.rfind(c, 0, o) for c in ";{}") + 1
        yield mask[start:m.start()], m.group(1), start


def _open_paren_around(mask: str, i: int, annotation: bool = True) -> int | None:
    """The '(' of the annotation (or of any call) whose arguments contain position i, or None (looks back 4000
    characters at most)."""
    depth = 0
    for j in range(i, max(i - 4000, -1), -1):
        if mask[j] == ")":
            depth += 1
        elif mask[j] == "(":
            if depth == 0:
                return j if not annotation or re.search(r"@[\w.]+\s*$", mask[max(j - 120, 0):j]) else None
            depth -= 1
        elif mask[j] == ";":
            return None
    return None


def _generic_args(ftype: str) -> list[str]:
    m = re.match(r"[\w.]+\s*<(.*)>\s*$", ftype, re.S)
    return [re.sub(r"<.*", "", x).strip().rsplit(".", 1)[-1] for x in split_top_level(m.group(1))] if m else []


def _named(args: str | None, extra: str) -> str:
    """Annotation arguments with name = ... put first."""
    a = (args or "").strip()
    return f"{extra}, {a}" if a else extra


def cm_openjpa_default_names(root: Path) -> tuple[list[str], list[str]]:
    """Write OpenJPA's default names into the mappings where Hibernate's default differs, so the existing tables and
    columns are found: element collections (column ELEMENT, maps KEY/VALUE), maps of entities (own join table, VALUE_<id>),
    secondary tables (<Entity>_<id>), @TableGenerator defaults."""
    changes, todo = [], []
    settings = original_openjpa_settings(root)
    defaults = settings.get("openjpa.jdbc.MappingDefaults", "")
    if re.search(r"\bpersistence\b|\bdefault\b|\w+\.\w+", re.sub(r"\(.*", "", defaults)):
        return changes, [f"openjpa.jdbc.MappingDefaults={defaults}: OpenJPA named tables and columns without an explicit name by "
                         f"that class - compare them with Hibernate's names (spring.jpa.hibernate.ddl-auto=validate against a copy)"]
    kinds = _persistent_kinds(root)
    if not kinds:
        return changes, todo
    db = _openjpa_database(root)
    # KEY and VALUE are keywords of H2 2.x and others: quoted, in the case the database stores unquoted names in
    q = (lambda n: n.lower()) if db in ("postgres", "mysql", "sqlserver", None) else (lambda n: f'\\"{n}\\"')
    model = EntityModel(root)
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|Embeddable|MappedSuperclass|TableGenerator)\b", t):
            continue
        new, pkg, notes, imports, shared = t, persistence_pkg(t), [], [], {}
        # @TableGenerator without a table or column names: OPENJPA_SEQUENCES_TABLE (ID, SEQUENCE_VALUE), row DEFAULT
        for s, e, args in sorted(annotation_spans(java_code_mask(new), "TableGenerator"), reverse=True):
            args = new[s:e][new[s:e].index("(") + 1:-1] if args is not None else None
            add = [f'{k} = "{v}"' for k, v in (("table", "OPENJPA_SEQUENCES_TABLE"), ("pkColumnName", "ID"),
                                                ("valueColumnName", "SEQUENCE_VALUE"), ("pkColumnValue", "DEFAULT"))
                   if ann_attr(args, k) is None]
            if args is None or not add:
                continue
            new = new[:s] + new[s:e][:new[s:e].index("(") + 1] + args.rstrip() + ", " + ", ".join(add) + ")" + new[e:]
            notes.append(f"@TableGenerator: {', '.join(add)}")
        # collections
        for ann in ("ElementCollection", "OneToMany", "ManyToMany"):
            for s, _, args in sorted(annotation_spans(java_code_mask(new), ann), reverse=True):
                a, fld = _field_block(new, s)
                if not fld:
                    continue
                ftype, fname, fs, _ = fld
                blk = new[a:fs]
                gen = _generic_args(ftype)
                is_map = re.match(r"(?:[\w.]+\.)?\w*Map\s*<", ftype) is not None and len(gen) == 2
                ind = re.match(r"[ \t]*", new[a:]).group(0)
                prop = fname if new[fs:].split("(")[0].count(";") or not fname.startswith("get") else fname[3:4].lower() + fname[4:]
                add = []
                if is_map and not re.search(r"@(?:[\w.]+\.)?MapKey\w*\b", blk) and kinds.get(gen[0]) is None:
                    add.append(f'@MapKeyColumn(name = "{q("KEY")}")')
                    imports.append("MapKeyColumn")
                elem = gen[-1] if gen else None
                owner = _enclosing_class(new, s)
                if kinds.get(owner) == "embeddable" and ann_attr(args, "mappedBy") is None \
                        and not re.search(r"@(?:[\w.]+\.)?(?:CollectionTable|JoinTable|JoinColumns?)\b", blk):
                    todo.append(f"{rel(p, root)}: {prop} in the embeddable {owner}: OpenJPA's table is {owner}_{prop} (join column "
                                f"{owner}_<id>), Hibernate's is named after the entity that embeds it - name it with @CollectionTable/@JoinTable")
                if ann != "ElementCollection" and not is_map and ann_attr(args, "mappedBy") is None and kinds.get(elem) == "entity" \
                        and not re.search(r"@(?:[\w.]+\.)?(?:JoinTable|JoinColumns?)\b", blk):
                    shared.setdefault((owner, elem), []).append(prop)
                if ann == "ElementCollection":
                    if elem and kinds.get(elem) != "embeddable" and not re.search(r"@(?:[\w.]+\.)?AttributeOverrides?\b", blk):
                        col = next(annotation_spans(blk, "Column"), None)
                        name = q("VALUE") if is_map else "element"
                        if not col:
                            add.append(f'@Column(name = "{name}")')
                            imports.append("Column")
                        elif ann_attr(col[2], "name") is None:
                            blk = blk[:col[0]] + f'@Column({_named(col[2], f"""name = "{name}" """.strip())})' + blk[col[1]:]
                            notes.append(f"{prop}: column {name}")
                elif is_map and elem and kinds.get(elem) == "entity" and ann_attr(args, "mappedBy") is None \
                        and not re.search(r"@(?:[\w.]+\.)?JoinColumns?\b", re.sub(r"@(?:[\w.]+\.)?JoinTable\s*\(.*", "", blk, flags=re.S)):
                    oid, eid = _id_column(root, model, owner), _id_column(root, model, elem)
                    jt = next(annotation_spans(blk, "JoinTable"), None)
                    if not oid or not eid or kinds.get(owner) != "entity":
                        todo.append(f"{rel(p, root)}: {prop}: OpenJPA kept this map in the table <owner table>_{prop} (KEY, VALUE_<id>) "
                                    f"- name them with @JoinTable/@MapKeyColumn, Hibernate's defaults differ")
                    elif not jt or not re.search(r"inverseJoinColumns", jt[2] or ""):
                        inv = f'inverseJoinColumns = @JoinColumn(name = "value_{eid}")'
                        if jt:
                            blk = _add_ann_attr(blk, jt[0], jt[1], jt[2], inv)
                        else:
                            add.append(f'@JoinTable(name = "{_table_name(new, owner)}_{prop}", {inv})')
                        imports += ["JoinTable", "JoinColumn"]
                        notes.append(f"{prop}: join table with value_{eid}")
                if add:
                    blk = blk + ("" if blk.endswith((" ", "\t", "\n")) else " ")
                    blk += "".join(x + ("\n" + ind if "\n" in blk.strip("\n") or blk.endswith("\n" + ind) else " ") for x in add)
                    notes.append(f"{prop}: " + ", ".join(re.sub(r"\\\"", "", re.search(r"@(\w+)", x).group(1) + " " + re.search(r'name = "(.*?)"[,)]', x).group(1)) for x in add))
                new = new[:a] + blk + new[fs:]
        for (owner, elem), props in shared.items():
            if len(props) > 1:
                todo.append(f"{rel(p, root)}: {', '.join(sorted(props))} of {owner} share the join table {_table_name(new, owner)}_"
                            f"{elem} (no @JoinTable; one column each) - Hibernate rewrites a List by deleting every row of the owner in "
                            f"that table, the other collection's too: give each its own @JoinTable and split the rows")
        # secondary tables
        for a, name, start in reversed(list(_annotated_classes(java_code_mask(new)))):
            if kinds.get(name) != "entity" or not re.search(r"@(?:[\w.]+\.)?Entity\b", a):
                continue
            end = start + len(a)
            head = new[start:end]
            st = next(annotation_spans(head, "SecondaryTable"), None)
            if st and "pkJoinColumns" not in (st[2] or "") and (oid := _id_column(root, model, name)):
                ename = unquote_java(ann_attr(next(annotation_spans(head, "Entity"))[2], "name")) or name
                head = _add_ann_attr(head, st[0], st[1], st[2], f'pkJoinColumns = @PrimaryKeyJoinColumn(name = "{ename}_{oid}")')
                imports.append("PrimaryKeyJoinColumn")
                notes.append(f"secondary table joined by {ename}_{oid}")
            new = new[:start] + head + new[end:]
        if new == t:
            continue
        for n in dict.fromkeys(imports):
            new = add_import(new, f"{pkg}.{n}")
        write_file(p, new)
        changes.append(f"{rel(p, root)}: OpenJPA's default names written into the mapping, Hibernate's differ ({'; '.join(notes)})")
    return changes, todo


def fix_openjpa_default_names(root: Path) -> tuple[list[str], list[str]]:
    """cm_openjpa_default_names once per branch: mappings added after the OpenJPA stage were written for Hibernate."""
    if read_state(root).get("openjpa_default_names"):
        return [], []
    changes, todo = cm_openjpa_default_names(root)
    write_state(root, openjpa_default_names=True)
    return openjpa_naming_defaults(root) + changes, todo


def _enclosing_class(text: str, pos: int) -> str | None:
    last = None
    for m in re.finditer(r"\bclass\s+(\w+)", java_code_mask(text)[:pos]):
        last = m.group(1)
    return last


def _table_name(text: str, cls: str) -> str:
    for a, name, start in _annotated_classes(java_code_mask(text)):
        if name == cls:
            head = text[start:start + len(a)]
            tab, en = next(annotation_spans(head, "Table"), None), next(annotation_spans(head, "Entity"), None)
            return unquote_java(ann_attr(tab[2], "name") if tab else None) or unquote_java(ann_attr(en[2], "name") if en else None) or cls
    return cls


def _id_column(root: Path, model: "EntityModel", cls: str | None) -> str | None:
    """Column name of the simple id of an entity (its @Column name or the attribute name); None: composite or unknown."""
    attr = model.id_of(cls) if cls else None
    if not attr:
        return None
    seen = set()
    while cls and cls not in seen:
        seen.add(cls)
        if attr in model.fields.get(cls, {}):
            for p in java_sources(root, main_only=True):
                t = read(p) or ""
                if not re.search(rf"\bclass\s+{re.escape(cls)}\b", t):
                    continue
                for s, _, _ in annotation_spans(java_code_mask(t), "Id"):
                    a, fld = _field_block(t, s)
                    if fld and _enclosing_class(t, s) == cls:
                        col = next(annotation_spans(t[a:fld[2]], "Column"), None)
                        return (unquote_java(ann_attr(col[2], "name")) if col else None) or attr
        cls = model.parent.get(cls)
    return attr


_POOLED_KEY = "hibernate.id.optimizer.pooled.preferred"


def fix_openjpa_id_blocks(root: Path) -> tuple[list[str], list[str]]:
    """Ids in blocks (allocationSize > 1, the default is 50): OpenJPA's generator table or sequence holds the first id of
    the next block, Hibernate's default optimizer 'pooled' reads it as the last id of a block and hands out ids that
    exist already (duplicate keys - verified by continuing an OpenJPA database). 'pooled-lo' reads it like OpenJPA."""
    block = None
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if "TableGenerator" not in t and "SequenceGenerator" not in t:
            continue
        for ann in ("TableGenerator", "SequenceGenerator"):
            for _, _, args in annotation_spans(t, ann):
                if (ann_attr(args, "allocationSize") or "50").strip() != "1":
                    block = block or rel(p, root)
    if not block:
        for p in walk(root):
            if p.suffix == ".xml" and "/src/main/" in p.as_posix() and "entity-mappings" in (t := read(p) or ""):
                for m in re.finditer(r"<(?:table|sequence)-generator\b[^>]*>", t):
                    if not re.search(r"allocation-size\s*=\s*[\"']1[\"']", m.group(0)):
                        block = block or rel(p, root)
    if not block or not _persistence_module(root):
        return [], []
    for p in walk(root):
        if p.suffix in (".properties", ".yml", ".yaml", ".xml", ".java") and "/src/test/" not in p.as_posix():
            t = read(p) or ""
            if re.search(r"pooled[._]preferred|POOLED_PREFERRED|PREFERRED_POOLED_OPTIMIZER", t) or re.search(r"\bpreferred\s*:\s*[\"']?pooled", t):
                return [], []
    hp = _hibernate_properties_file(root)
    entry = (f"# spring-migrate: OpenJPA's sequences and generator tables hold the first id of the next block; Hibernate's default\n"
             f"# (pooled) takes it for the last one and would hand out ids that exist already\n{_POOLED_KEY}=pooled-lo\n")
    changes = []
    tests = [p for p in walk(root) if p.name == "hibernate.properties" and p.parent.as_posix().endswith("/src/test/resources")]
    for f in [hp] + tests:
        cur = read(f) or "" if f.exists() else ""
        if _POOLED_KEY in cur:
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        write_file(f, (cur.rstrip("\n") + "\n\n" if cur.strip() else "") + entry)
        changes.append(f"{rel(f, root)}: {_POOLED_KEY}=pooled-lo - ids continue where OpenJPA stopped ({block} allocates ids in "
                       f"blocks; with Hibernate's default they collide with existing rows)")
    return changes, []


def cm_openjpa_code_props(root: Path) -> tuple[list[str], list[str]]:
    """openjpa.* JPA properties set in code (map.put("openjpa.X", "v"), props.setProperty(..), Map.of/entry(..)): translated
    in place; a statement that only set an OpenJPA-only setting is removed; what has no equivalent gets a TODO comment."""
    changes, todo = [], []
    simple = re.compile(r'^[ \t]*[\w$.()\[\]]+\s*\.\s*(?:put|setProperty|putIfAbsent)\s*\(\s*"openjpa\.[\w.]+"\s*,[^;]*\)\s*;[ \t]*(?://.*)?$')
    for p in java_sources(root):
        t = read(p) or ""
        if '"openjpa.' not in t:
            continue
        lines, out, n, dropped = t.splitlines(keepends=True), [], 0, []
        for line in lines:
            if line.lstrip().startswith(("//", "*", "/*")) or '"openjpa.' not in line:
                out.append(line)                           # (an earlier run's TODO comments stay as they are: idempotent)
                continue
            for m in reversed(list(re.finditer(r"\"(openjpa\.[\w.]+)\"\s*,\s*(\"(?:[^\"\\]|\\.)*\")?", line))):
                keep, note = map_openjpa_property(m.group(1), unquote_java(m.group(2)) or "")
                keep = [(k, v) for k, v in keep if not k.startswith("logging.")]
                if keep:
                    seg = f'"{keep[0][0]}", ' + (json.dumps(keep[0][1]) if m.group(2) and keep[0][1] != unquote_java(m.group(2))
                                                 else (m.group(2) or ""))
                    line = line[:m.start()] + (seg if m.group(2) else f'"{keep[0][0]}", ') + line[m.end():]
                    n += 1
                elif simple.match(line.rstrip("\r\n")):
                    ind = re.match(r"[ \t]*", line).group(0)
                    if openjpa_note_is_info(note):
                        line = ""
                        dropped.append(m.group(1))
                    else:
                        line = f"{ind}// TODO(spring-migrate): OpenJPA property dropped ({note}): {line.strip()}\n"
                        todo.append(f"{rel(p, root)}: {m.group(1)} set in code: {note}")
                    n += 1
                    break
                else:
                    todo.append(f"{rel(p, root)}: {m.group(1)} set in code (not a plain put/setProperty statement - remove it "
                                f"by hand): {note}")
            out.append(line)
        new = "".join(out)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {n} openjpa.* propert(ies) set in code translated/removed"
                           + (f" (dropped, they only steered OpenJPA: {', '.join(dropped)})" if dropped else ""))
    return changes, todo          # configuration files: openjpa_config_properties / openjpa_property_maps


def cm_openjpa_agent(root: Path) -> tuple[list[str], list[str]]:
    changes = []
    agent = r"-javaagent:[^\s\"',]*openjpa[^\s\"',]*"
    for p in walk(root):
        if not (p.name.startswith("Dockerfile") or p.suffix in (".sh", ".cmd", ".bat", ".service", ".env", ".conf", ".yml", ".yaml")
                or p.name in ("Jenkinsfile", "pom.xml", "build.gradle", "build.gradle.kts", "Procfile", "jvm.config")):
            continue
        t = read(p)
        if not t or "openjpa" not in t.lower():
            continue
        new = re.sub(r"\"" + agent + r"\"\s*,\s*", "", t)            # exec-form JSON array element
        new = re.sub(r"[ \t]*" + agent, "", new)
        new = re.sub(r"(?im)^[ \t]*(?:COPY|ADD)\s+\S*openjpa[-\w.]*\.jar\s+\S+[ \t]*\r?\n", "", new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: removed the OpenJPA enhancer javaagent")
    return changes, []


# --------------------------------------------------------------------------- #
# Post-fixers that run after the OpenRewrite recipes of a stage
# --------------------------------------------------------------------------- #
def fix_quoted_properties(root: Path, base_rev: str | None) -> list[str]:
    """OpenRewrite writes some new .properties values as "..." (e.g. springdoc.group-configs). In .properties the quotes
    become part of the value. Unquote values on lines this stage added."""
    changes = []
    for f in config_files(root):
        if f.suffix != ".properties":
            continue
        t = read(f) or ""
        before = ""
        if base_rev:
            r = subprocess.run(["git", "show", f"{base_rev}:{rel(f, root)}"], cwd=root, capture_output=True)
            before = decode_text(r.stdout)[0] if r.returncode == 0 else ""
        old_lines = set(before.splitlines())
        out, n = [], 0
        for line in t.splitlines():
            m = re.match(r'^(\s*[^#!\s][^=:]*?\s*[=:]\s*)"(.*)"\s*$', line)
            if m and line not in old_lines and (base_rev or re.match(r"\s*(springdoc|logging\.pattern)\.", line)):
                line = m.group(1) + m.group(2)
                n += 1
            out.append(line)
        if n:
            write_file(f, "\n".join(out) + ("\n" if t.endswith("\n") else ""))
            changes.append(f"{rel(f, root)}: unquoted {n} value(s) that OpenRewrite wrote with literal quotes")
    return changes


def fix_springdoc_leftovers(root: Path) -> list[str]:
    changes = []
    srcs = list(java_sources(root))
    has_openapi_bean = any(re.search(r"\bOpenAPI\s+\w+\s*\(", read(p) or "") for p in srcs)
    for p in srcs:
        t = read(p) or ""
        new = re.sub(r"\"/v2/api-docs(?:/\*\*)?\"", '"/v3/api-docs/**"', t)
        if not has_openapi_bean and "io.swagger.v3.oas.models.info.Info" in new and "@Configuration" in new:
            m = re.search(r"(?:private|protected|public)?\s*(?:static\s+)?Info\s+(\w+)\s*\(\s*\)\s*\{", new)
            if m:
                last = new.rstrip().rfind("}")
                bean = (f"\n    /** Added by spring-migrate: Springfox's Docket.apiInfo(...) became springdoc's OpenAPI bean. */\n"
                        f"    @Bean\n    public OpenAPI openApi() {{\n        return new OpenAPI().info({m.group(1)}());\n    }}\n")
                new = new[:last].rstrip("\n") + "\n" + bean + new[last:]
                new = add_import(new, "io.swagger.v3.oas.models.OpenAPI")
                new = add_import(new, "org.springframework.context.annotation.Bean")
                has_openapi_bean = True
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: springdoc follow-ups (OpenAPI info bean / /v3/api-docs paths)")
    return changes


def _chain_call_span(text: str, name: str, start: int = 0):
    """Next `.name(args)` at or after start: (dot index, index after the closing paren, args) or None."""
    m = re.compile(r"\.\s*" + name + r"\s*\(").search(text, start)
    if not m:
        return None
    e = balanced(text, m.end() - 1)
    return (m.start(), e + 1, text[m.end():e]) if e != -1 else None


def fix_httpclient5_ssl(root: Path) -> tuple[list[str], list[str]]:
    """HttpClient 5's HttpClientBuilder has no setSSLContext/setSSLHostnameVerifier: TLS belongs to the connection manager.
    SSLConnectionSocketFactoryBuilder works on every 5.x (deprecated from 5.4 on, in favour of TlsSocketStrategy)."""
    changes, todo = [], []
    for p in java_sources(root):
        t = read(p) or ""
        if "org.apache.hc.client5" not in t or not re.search(r"\.\s*setSSL(?:Context|HostnameVerifier)\s*\(", t):
            continue
        new, pos, n, ignored = t, 0, 0, 0
        while True:
            found = [c for c in (_chain_call_span(new, name, pos) for name in ("setSSLContext", "setSSLHostnameVerifier")) if c]
            if not found:
                break
            first = min(found)[0]
            # the calls of this builder chain (up to the end of the statement)
            stmt_end = new.find(";", first)
            calls = {name: c for name in ("setSSLContext", "setSSLHostnameVerifier")
                     if (c := _chain_call_span(new, name, pos)) and c[0] < stmt_end}
            chain = new[new.rfind(";", 0, first) + 1:stmt_end]
            if re.search(r"\.\s*setConnectionManager\s*\(", chain):
                repl = ""                                          # HttpClient 4 ignored both next to a connection manager
                ignored += 1
            else:
                ctx, hv = calls.get("setSSLContext"), calls.get("setSSLHostnameVerifier")
                sf = ("SSLConnectionSocketFactoryBuilder.create()" + (f".setSslContext({ctx[2].strip()})" if ctx else "")
                      + (f".setHostnameVerifier({hv[2].strip()})" if hv else ""))
                repl = (f".setConnectionManager(PoolingHttpClientConnectionManagerBuilder.create()"
                        f".setSSLSocketFactory({sf}.build()).build())")
                n += 1
            for a, b, _ in sorted(calls.values(), reverse=True):
                ls, le = new.rfind("\n", 0, a) + 1, new.find("\n", b)
                if a == first and repl:
                    new = new[:a] + repl + new[b:]
                elif le != -1 and not new[ls:a].strip() and not new[b:le].strip():
                    new = new[:ls] + new[le + 1:]                  # the call had its own line
                else:
                    new = new[:a] + new[b:]
            pos = first + len(repl)
        if n:
            for imp in ("org.apache.hc.client5.http.impl.io.PoolingHttpClientConnectionManagerBuilder",
                        "org.apache.hc.client5.http.ssl.SSLConnectionSocketFactoryBuilder"):
                new = add_import(new, imp)
        if write_if_changed(p, t, new):
            if n:
                changes.append(f"{rel(p, root)}: HttpClient 5 TLS: setSSLContext/setSSLHostnameVerifier -> connection manager with an SSL "
                               f"socket factory")
            if ignored:
                changes.append(f"{rel(p, root)}: setSSLContext/setSSLHostnameVerifier next to setConnectionManager(...) removed - "
                               f"HttpClient 4 ignored them there, HttpClient 5 does not have them (TLS is set on the connection manager)")
    return changes, todo


_XSS = "XXssProtectionHeaderWriter.HeaderValue."


def fix_batch5_launcher(root: Path) -> list[str]:
    """Spring Batch 5 renamed SimpleJobLauncher to TaskExecutorJobLauncher (SimpleJobLauncher is gone in Batch 6)."""
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if "SimpleJobLauncher" not in t or "org.springframework.batch" not in t:
            continue
        new = re.sub(r"\borg\.springframework\.batch\.core\.launch\.support\.SimpleJobLauncher\b",
                     "org.springframework.batch.core.launch.support.TaskExecutorJobLauncher", t)
        new = re.sub(r"(?<![\w.])SimpleJobLauncher\b", "TaskExecutorJobLauncher", new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: Spring Batch 5 SimpleJobLauncher -> TaskExecutorJobLauncher")
    return changes


def fix_xss_block(root: Path) -> list[str]:
    """Spring Security 6 removed XXssConfig.block(boolean)/xssProtectionEnabled(boolean): headerValue(HeaderValue.X)."""
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if "xssProtection" not in t or not re.search(r"\.\s*(?:block|xssProtectionEnabled)\s*\(\s*(?:true|false)\s*\)", t):
            continue
        new = re.sub(r"\.(\s*)block\s*\(\s*true\s*\)", rf".\1headerValue({_XSS}ENABLED_MODE_BLOCK)", t)
        new = re.sub(r"\.(\s*)block\s*\(\s*false\s*\)", rf".\1headerValue({_XSS}ENABLED)", new)
        new = re.sub(r"\.(\s*)xssProtectionEnabled\s*\(\s*true\s*\)", rf".\1headerValue({_XSS}ENABLED)", new)
        new = re.sub(r"\.(\s*)xssProtectionEnabled\s*\(\s*false\s*\)", rf".\1headerValue({_XSS}DISABLED)", new)
        # enabled(x).block(y) became two headerValue calls: Spring Security 5 sent "0" when disabled, else block wins
        rank = {"DISABLED": 2, "ENABLED_MODE_BLOCK": 1, "ENABLED": 0}
        pair = re.compile(r"\.headerValue\(" + re.escape(_XSS) + r"(\w+)\)(\s*)\.headerValue\(" + re.escape(_XSS) + r"(\w+)\)")
        while pair.search(new):
            new = pair.sub(lambda m: f".headerValue({_XSS}{max(m.group(1), m.group(3), key=lambda v: rank.get(v, 0))})", new)
        new = add_import(new, "org.springframework.security.web.header.writers.XXssProtectionHeaderWriter")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: X-XSS-Protection block()/xssProtectionEnabled() -> headerValue(HeaderValue...)")
    return changes


def _base_matches(root: Path, pattern: str, globs=("*.java", "*.kt")) -> bool:
    """The commit the migration started from has a source file matching the (extended) regex."""
    base = migration_base(root)
    return bool(base) and bool(git(root, "grep", "-l", "-E", pattern, base, "--", *globs, check=False).strip())


_DISPATCH_PERMIT = ".dispatcherTypeMatchers({t}.FORWARD, {t}.ERROR).permitAll()"


def fix_security_dispatch_types(root: Path) -> tuple[list[str], list[str]]:
    """Spring Security 6 authorizes every dispatch, Security 5 only the request itself: an error of a permitAll endpoint
    (anonymous 400/404/500) now dispatches to /error under anyRequest().authenticated() and turns into an empty 401, a
    controller's forward to a JSP view asks for a login (verified on Boot 2.7 / 3.5 / 4.1 over HTTP - MockMvc tests do not
    see it, they make no error dispatch). Permitting FORWARD and ERROR dispatches first is the Spring Security migration
    guide's way back: they only reach the error page and views of requests that were authorized already."""
    changes, todo = [], []
    if not _base_matches(root, r"WebSecurityConfigurerAdapter|\.authorizeRequests\s*\(|javax\.servlet"):
        return changes, todo                       # the rules were written for Security 6 already
    state = read_state(root)
    done = set(state.get("security_dispatch_permits") or [])
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"\.\s*authorize(?:Http)?Requests\s*\(", t) or rel(p, root) in done \
                or re.search(r"dispatcherTypeMatchers|shouldFilterAllDispatcherTypes|filterSecurityInterceptorOncePerRequest", t):
            continue
        imported = add_import(t, "jakarta.servlet.DispatcherType")
        typ = "DispatcherType" if re.search(r"(?m)^import\s+jakarta\.servlet\.(?:DispatcherType|\*)\s*;", imported) \
            else "jakarta.servlet.DispatcherType"
        permit = _DISPATCH_PERMIT.format(t=typ)
        mask = java_code_mask(t)
        edits = []
        for m in re.finditer(r"\.\s*authorize(?:Http)?Requests\s*\(", mask):
            i = m.end()
            lm = re.match(r"\s*\)", mask[i:]) or re.match(r"\s*(\w+)\s*->\s*", mask[i:])
            if lm and lm.lastindex is None:           # authorizeHttpRequests() - the registry chain follows
                at = i + lm.end()
            elif lm and mask[i + lm.end()] == "{":    # r -> { r.requestMatchers(...)...; }
                at = i + lm.end() + 1
                nl = re.match(r"[ \t]*\n([ \t]*)", mask[at:])
                edits.append((at, "\n" + nl.group(1) + lm.group(1) + permit + ";" if nl else " " + lm.group(1) + permit + ";"))
                continue
            elif lm and re.match(re.escape(lm.group(1)) + r"\b\s*\.", mask[i + lm.end():]):   # r -> r.requestMatchers(...)...
                at = i + lm.end() + len(lm.group(1))
            else:
                todo.append(f"{rel(p, root)}:{t.count(chr(10), 0, m.start()) + 1}: Spring Security 6 also authorizes error and "
                            f"forward dispatches - add `{permit.lstrip('.')}` as the first rule, else errors of permitAll "
                            f"endpoints become 401")
                continue
            nxt = re.match(r"[ \t]*\n([ \t]*)\.", mask[at:])
            edits.append((at, "\n" + nxt.group(1) + permit if nxt else permit))
        if not edits:
            continue
        new = t
        for at, text in sorted(edits, reverse=True):
            new = new[:at] + text + new[at:]
        new = add_import(new, "jakarta.servlet.DispatcherType")
        write_file(p, new)
        done.add(rel(p, root))
        changes.append(f"{rel(p, root)}: FORWARD/ERROR dispatches permitted first ({len(edits)} rule set(s)) - Spring Security 6 "
                       f"authorizes them, so errors of permitAll endpoints became 401 and forwards to views asked for a login")
    if done != set(state.get("security_dispatch_permits") or []):
        write_state(root, security_dispatch_permits=sorted(done))
    return changes, todo


_LOGIN_CALL_RX = re.compile(r"SecurityContextHolder\s*\.\s*getContext\s*\(\s*\)\s*\.\s*setAuthentication\s*\(\s*(?!null\s*\))")
_SET_CONTEXT_RX = re.compile(r"SecurityContextHolder\s*\.\s*setContext\s*\(")
_LOGIN_FILTER_RX = re.compile(r"\bclass\s+\w+[^{]*\bextends\s+(?:[\w.]+\.)?(?:AbstractAuthenticationProcessingFilter|"
                              r"UsernamePasswordAuthenticationFilter)\b")
_PER_REQUEST_RX = re.compile(r"\bclass\s+\w+[^{]*\b(?:extends\s+(?:[\w.]+\.)?\w*Filter(?:Bean)?\b|"
                             r"implements\s+[^{]*\b(?:Filter|HandlerInterceptor|ChannelInterceptor|AsyncHandlerInterceptor)\b)")
_BACKGROUND_RX = re.compile(r"@(?:Scheduled|Async|\w*Listener)\b|\bimplements\s+[^{]*\b(?:Runnable|Callable|TaskDecorator|Tasklet|"
                            r"CommandLineRunner|ApplicationRunner|MessageListener)\b")
_WEB_RX = re.compile(r"@(?:Rest)?Controller\b|@(?:Request|Get|Post|Put|Delete|Patch)Mapping\b|\bHttpServlet(?:Request|Response)\b|"
                     r"\bHttpSession\b")
_EXPLICIT_SAVE = "{v}.securityContext(securityContext -> securityContext.requireExplicitSave(false));"


def _code_logins(root: Path) -> list[str]:
    """Main sources that log users in themselves and relied on Spring Security 5 saving the SecurityContext in the
    session: controllers/services that set an authentication, custom login filters (AbstractAuthenticationProcessingFilter
    keeps the login only for the request in Security 6). Per-request filters and interceptors authenticate every request
    again, background jobs have no session - neither counts."""
    srcs = [(p, java_code_mask(read(p) or "")) for p in java_sources(root, main_only=True)]
    repo_set = any(re.search(r"\bsetSecurityContextRepository\s*\(|\bAbstractAuthenticationFilterConfigurer\b", m) for _, m in srcs)
    out = []
    for p, mask in srcs:
        if _LOGIN_FILTER_RX.search(mask):
            if not repo_set:
                out.append(rel(p, root))
        elif (_LOGIN_CALL_RX.search(mask) or _SET_CONTEXT_RX.search(mask) and re.search(r"\.\s*setAuthentication\s*\(\s*(?!null\s*\))", mask)) \
                and not _PER_REQUEST_RX.search(mask) and (_WEB_RX.search(mask) or not _BACKGROUND_RX.search(mask)):
            out.append(rel(p, root))
    return out


def fix_security_context_save(root: Path) -> tuple[list[str], list[str]]:
    """Spring Security 6 no longer saves the SecurityContext at the end of a request, only its own login filters save the
    login: code that logs users in itself (SecurityContextHolder...setAuthentication in a controller or service, custom
    AbstractAuthenticationProcessingFilter subclasses) lost the login with the next request (verified on Boot 2.7 / 3.5 /
    4.1 over HTTP: no session cookie, then 401). requireExplicitSave(false) is the migration guide's opt-out and keeps
    those logins as Security 5 did. Only for chains with a session (not STATELESS) and rules written for Security 5."""
    changes, todo = [], []
    why = _code_logins(root)
    if not why or not _base_matches(root, r"WebSecurityConfigurerAdapter|\.authorizeRequests\s*\(|javax\.servlet"):
        return changes, todo
    state = read_state(root)
    done = set(state.get("security_context_saves") or [])
    names = ", ".join(why[:2]) + (f" and {len(why) - 2} more" if len(why) > 2 else "")
    classes = ", ".join(Path(w).stem for w in why[:3]) + (", ..." if len(why) > 3 else "")
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if "SecurityFilterChain" not in t or "requireExplicitSave" in t or rel(p, root) in done:
            continue
        mask = java_code_mask(t)
        edits = []
        for m in re.finditer(r"\b(?:Default)?SecurityFilterChain\s+\w+\s*\(", mask):
            close = balanced(mask, m.end() - 1)
            if close == -1:
                continue
            pm = re.search(r"(?<![\w$])(?:[\w.]+\.)?HttpSecurity\s+(\w+)\s*(?:,|$)", mask[m.end():close])
            body_open = re.match(r"[^{;]*\{", mask[close + 1:])
            if not pm or not body_open:
                continue
            start = close + 1 + body_open.end()
            depth, j = 1, start
            while j < len(mask) and depth:
                depth += {"{": 1, "}": -1}.get(mask[j], 0)
                j += 1
            if "STATELESS" in mask[start:j]:
                continue                            # no session to keep a login in
            stmt = _EXPLICIT_SAVE.format(v=pm.group(1))
            nl = re.match(r"[ \t]*\n(?:[ \t]*\n)*([ \t]*)\S", mask[start:j])
            if nl:
                at = start + nl.start(1)
                ind = nl.group(1)
                edits.append((at, f"{ind}// spring-migrate: logins made in code ({classes}) stay in the session, as with "
                                  f"Spring Security 5\n{ind}{stmt}\n"))
            else:
                edits.append((start, " " + stmt))
        if not edits:
            continue
        new = t
        for at, text in sorted(edits, reverse=True):
            new = new[:at] + text + new[at:]
        write_file(p, new)
        done.add(rel(p, root))
        changes.append(f"{rel(p, root)}: logins made in code are saved in the session again ({len(edits)} chain(s)) - Spring "
                       f"Security 6 only saves those of its own login filters; {names} log(s) users in")
    if done != set(state.get("security_context_saves") or []):
        write_state(root, security_context_saves=sorted(done))
    return changes, todo


_JACKSON2_JSON_CLASS = "Jackson2JsonConfiguration"
_JACKSON2_NAMING_JAVA = """
    /**
     * Jackson 2's naming rule: the upper-case letters at the start of the name after get/set/is (or a builder's prefix)
     * in lower case - getURL() is "url", getSVNummer() "svnummer", getxValue() "xValue".
     */
    static class Jackson2Naming extends DefaultAccessorNamingStrategy.Provider {

        Jackson2Naming() {
            super("set", "with", "get", "is", null);
        }

        @Override
        public AccessorNamingStrategy forPOJO(MapperConfig<?> config, AnnotatedClass valueClass) {
            return new Names(config, valueClass, _setterPrefix, _getterPrefix, _isGetterPrefix);
        }

        @Override
        public AccessorNamingStrategy forBuilder(MapperConfig<?> config, AnnotatedClass builderClass, BeanDescription valueType) {
            AnnotationIntrospector introspector = config.getAnnotationIntrospector();
            String prefix = valueType == null ? null : introspector.findBuilderPrefix(config, valueType.getClassInfo());
            if (prefix == null) {
                JsonPOJOBuilder.Value builder = introspector.findPOJOBuilderConfig(config, builderClass);
                prefix = builder == null ? _withPrefix : builder.withPrefix;
            }
            return new Names(config, builderClass, prefix, _getterPrefix, _isGetterPrefix);
        }

        static class Names extends DefaultAccessorNamingStrategy {

            Names(MapperConfig<?> config, AnnotatedClass forClass, String mutatorPrefix, String getterPrefix, String isGetterPrefix) {
                super(config, forClass, mutatorPrefix, getterPrefix, isGetterPrefix, null);
            }

            @Override
            protected String stdManglePropertyName(String basename, int offset) {
                int end = basename.length();
                if (end == offset) {
                    return null;
                }
                StringBuilder name = new StringBuilder(end - offset);
                int i = offset;
                for (; i < end; i++) {
                    char c = basename.charAt(i);
                    char lower = Character.toLowerCase(c);
                    if (c == lower) {
                        break;
                    }
                    name.append(lower);
                }
                return name.append(basename, i, end).toString();
            }
        }
    }
"""


def _jackson2_json_java(pkg: str, naming: list[str], locales: list[str]) -> str:
    """The generated JsonMapperBuilderCustomizer: Jackson 2's property names and/or Locale format, as the code needs."""
    def ev(items):
        return ", ".join(items[:4]) + (f" and {len(items) - 4} more" if len(items) > 4 else "")
    imports = ["org.springframework.boot.jackson.autoconfigure.JsonMapperBuilderCustomizer",
               "org.springframework.context.annotation.Bean", "org.springframework.context.annotation.Configuration"]
    doc, body = [], []
    if naming:
        imports += ["tools.jackson.databind.AnnotationIntrospector", "tools.jackson.databind.BeanDescription",
                    "tools.jackson.databind.annotation.JsonPOJOBuilder", "tools.jackson.databind.cfg.MapperConfig",
                    "tools.jackson.databind.introspect.AccessorNamingStrategy",
                    "tools.jackson.databind.introspect.AnnotatedClass", "tools.jackson.databind.introspect.DefaultAccessorNamingStrategy"]
        doc += [" * <p>Property names as Jackson 2 derived them from getters and setters. Jackson 3 follows the JavaBeans rules:",
                ' * getURL() became "URL" (was "url"), getSVNummer() "SVNummer" (was "svnummer"), and accessors with a',
                " * lower-case letter after get/set/is (getxValue()) are no properties any more - clients would see other names and",
                f" * the values they send would be dropped. Found in: {ev(naming)}."]
        body.append("builder.accessorNaming(new Jackson2Naming());")
    if locales:
        imports += ["java.util.Locale", "tools.jackson.databind.module.SimpleModule", "tools.jackson.databind.ser.std.ToStringSerializer"]
        doc += [" * <p>Locale values as Jackson 2 wrote them (de_DE; Jackson 3 writes the language tag de-DE). Found in: "
                f"{ev(locales)}."]
        body.append('builder.addModule(new SimpleModule("jackson2-locale").addSerializer(Locale.class, ToStringSerializer.instance));')
    imports.sort(key=lambda i: (not i.startswith("java."), i))
    lines = [f"package {pkg};", ""] + [f"import {i};" for i in imports] + [
        "", "/**", " * Added by spring-migrate: JSON as the application wrote and read it with Jackson 2.", *doc,
        " * Remove this class once the clients use the Jackson 3 format.", " */",
        "@Configuration(proxyBeanMethods = false)", f"class {_JACKSON2_JSON_CLASS} {{", "", "    @Bean",
        "    JsonMapperBuilderCustomizer jackson2Json() {"]
    if len(body) == 1:
        lines.append(f"        return builder -> {body[0][:-1]};")
    else:
        lines += ["        return builder -> {"] + [f"            {b}" for b in body] + ["        };"]
    lines.append("    }")
    return "\n".join(lines) + "\n" + (_JACKSON2_NAMING_JAVA if naming else "") + "}\n"


_NOT_JSON_CLASS_RX = re.compile(r"@(?:Service|Component|Repository|Controller|RestController|Configuration|ControllerAdvice|"
                                r"RestControllerAdvice|SpringBootApplication|Mapper)\b")
_FIRST_TYPE_RX = re.compile(r"(@interface|\bclass|\binterface|\benum|\brecord)\s+\w")
_LOMBOK_ACCESSORS_RX = re.compile(r"@(?:lombok\.)?(?:Data|Value|Getter|Setter)\b")


def _jackson2_name(s: str) -> str:
    """Jackson 2: the leading upper-case letters lower-cased (URL -> url, SVNummer -> svnummer)."""
    i = 0
    while i < len(s) and s[i].isupper():
        i += 1
    return s[:i].lower() + s[i:]


def _jackson3_name(s: str) -> str | None:
    """Jackson 3 (JavaBeans rules): unchanged when the first two letters are upper case, else the first one lower-cased;
    None (no property) when the name does not start with an upper-case letter."""
    if not s or not s[0].isupper():
        return None
    return s if len(s) > 1 and s[1].isupper() else s[0].lower() + s[1:]


def _jackson3_differences(root: Path) -> tuple[list[str], list[str]]:
    """(accessors, locales) of classes that may be JSON: getters/setters (hand-written or generated by Lombok) whose
    property Jackson 3 names differently than Jackson 2, as 'Class.getURL()' / 'Class.sVNummer (Lombok)', and Locale
    properties (Jackson 3 writes the language tag)."""
    found, locales = [], []
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        mask = java_code_mask(t)
        first = _FIRST_TYPE_RX.search(mask)       # the file's own type: interfaces, enums and annotations are no JSON
        if not first or first.group(1) not in ("class", "record") or _NOT_JSON_CLASS_RX.search(mask):
            continue
        cls = p.stem
        lm = re.search(r"(?<![\w.])(?:java\.util\.)?Locale\s+(get\w*\s*\(\s*\)|\w+\s*[;=])", mask)
        if lm:
            locales.append(cls + "." + re.sub(r"[\s;=]", "", lm.group(1)))
        if re.search(r"@(?:lombok\.experimental\.)?Accessors\s*\(", mask):
            continue
        for m in re.finditer(r"\b(get|set|is)(\w+)\s*\(([^()]*)\)\s*(?:throws[^{;]*)?\{", mask):
            head = mask[max(mask.rfind(";", 0, m.start()), mask.rfind("}", 0, m.start()), mask.rfind("{", 0, m.start())) + 1:m.start()]
            if re.search(r"\bstatic\b", head) or re.search(r"@Json(?:Property|Ignore|Getter|Setter|AnyGetter|AnySetter|Value)\b",
                                                          t[m.start() - len(head):m.start()]):
                continue
            prefix, s, params = m.group(1), m.group(2), m.group(3).strip()
            rtype = re.sub(r"@\w+(?:\([^)]*\))?|\b(?:public|protected|private|final|synchronized|abstract|default)\b", "", head).strip()
            if prefix == "set" and (not params or "," in params) or prefix != "set" and (params or not rtype or rtype == "void") \
                    or prefix == "is" and rtype not in ("boolean", "Boolean"):
                continue
            if _jackson3_name(s) != _jackson2_name(s):
                found.append(f"{cls}.{prefix}{s}()")
        if not _LOMBOK_ACCESSORS_RX.search(mask):
            continue
        class_level = re.search(r"@(?:lombok\.)?(?:Data|Value|Getter|Setter)\b[^;{]*?\bclass\s", mask)
        for m in re.finditer(r"(?m)^[ \t]*((?:@[\w.]+(?:\([^)]*\))?\s+)*)(?:private|protected|public)\s+((?:final|transient|volatile)\s+)*"
                             r"(?!static\b)([\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*)\s+(\w+)\s*(?:=[^;]*)?;", mask):
            if not class_level and not re.search(r"@(?:lombok\.)?(?:Getter|Setter)\b", m.group(1)):
                continue
            name, typ = m.group(4), m.group(3).strip()
            s = name[2:] if typ == "boolean" and re.match(r"is[A-Z]", name) else name[:1].upper() + name[1:]
            if _jackson3_name(s) != _jackson2_name(s):
                found.append(f"{cls}.{name} (Lombok)")
    return found, locales


def _module_closure(root: Path, mod: Path) -> set[Path]:
    """mod and the modules of this build it depends on, directly or through each other (Maven artifactIds of the build,
    Gradle project(':x') references), with the parent POMs of the build they inherit dependencies from."""
    arts = {pom_coords(read(b) or "")[1]: b.parent for b in build_files(root) if b.name == "pom.xml"}
    out, todo = set(), [mod]
    while todo:
        m = todo.pop()
        bf = module_build_file(m)
        if m in out or not bf:
            continue
        out.add(m)
        t = read(bf) or ""
        if bf.name == "pom.xml":
            todo += [arts[a] for _, _, _, a in pom_dependency_blocks(t) if a in arts]
            todo += [a.parent for a in reactor_ancestors(root, bf)[1:]]
        else:
            todo += [root / g.replace(":", "/") for g in re.findall(r"project\s*\(\s*(?:path\s*[:=]\s*)?['\"]:?([\w\-.:]+)['\"]", t)]
            todo.append(root)
    return out


def _uses_boot_json(root: Path, mod: Path) -> bool:
    """Boot's Jackson support (spring-boot-jackson) is on the application's classpath: a web or JSON starter in its build
    or the modules it depends on, or controllers that answer with JSON."""
    mods = _module_closure(root, mod)
    builds = "".join(read(module_build_file(m)) or "" for m in mods)
    if re.search(r"spring-boot-starter-(?:web|webmvc|webflux|json|jackson|websocket|hateoas|data-rest|jersey)\b|"
                 r"spring-boot-jackson\b", builds):
        return True
    return any(re.search(r"@RestController\b|@ResponseBody\b", java_code_mask(read(p) or ""))
               for p in java_sources(root, main_only=True) if module_of(p, root) in mods)


def fix_jackson2_json(root: Path) -> tuple[list[str], list[str]]:
    """Boot 4 serializes with Jackson 3, whose defaults change what clients see and what they may send (verified over HTTP
    against Boot 3.5): properties sorted alphabetically, java.util.Date/Calendar written with 'Z' instead of '+00:00',
    null for a primitive and trailing tokens after the JSON rejected with 400. spring.jackson.use-jackson2-defaults=true
    is Boot's switch back. Jackson 3 also names acronym and lower-case accessors (getURL(), getxValue(), Lombok fields
    like sVNummer) by the JavaBeans rules and writes Locale as a language tag - where the code has such properties, a
    generated JsonMapperBuilderCustomizer keeps Jackson 2's names and Locale format."""
    changes, todo = [], []
    builds = "".join(read(b) or "" for b in build_files(root))
    if re.search(r"spring-boot(?:-starter)?-jackson2\b", builds):
        return changes, todo                      # stays on Jackson 2 on purpose
    state = read_state(root)
    done = state.get("jackson2_json") or {}
    renamed, locales = None, None
    json_mods: dict[Path, bool] = {}              # several applications in one module: asked once
    for mod, pkg, app in boot_apps(root):
        if mod not in json_mods:
            json_mods[mod] = _uses_boot_json(root, mod)
        if not json_mods[mod]:
            continue                              # no Boot JSON support in this application: nothing to keep (and to compile)
        if renamed is None:
            renamed, locales = _jackson3_differences(root)
        key = rel(mod / "src/main/resources", root) if mod != root else "src/main/resources"
        if key not in done.get("defaults", []) and not any(
                ConfigFile(f).get("spring.jackson.use-jackson2-defaults") is not None
                for f in config_files(root, include_test=False) if module_of(f, root) == mod):
            c = main_config(root, mod)
            c.put("spring.jackson.use-jackson2-defaults", "true",
                  comment="spring-migrate: JSON as with Jackson 2 - property order, date format, null for primitives, trailing "
                          "content (Jackson 3 changed these defaults)")
            if c.save():
                changes.append(f"{rel(c.path, root)}: spring.jackson.use-jackson2-defaults=true - Jackson 3 sorts properties "
                               f"alphabetically, writes dates with 'Z' and rejects null for primitives and trailing content")
            done.setdefault("defaults", []).append(key)
        target = app.parent / f"{_JACKSON2_JSON_CLASS}.java"
        if (renamed or locales) and pkg and not target.exists() and rel(target, root) not in done.get("config", []):
            write_file(target, _jackson2_json_java(pkg, renamed, locales))
            what = " and ".join(x for x, on in (("property names", renamed), ("Locale format", locales)) if on)
            changes.append(f"{rel(target, root)}: JSON {what} of Jackson 2 kept ({', '.join((renamed + locales)[:4])}"
                           f"{', ...' if len(renamed + locales) > 4 else ''}) - Jackson 3 names acronym and lower-case "
                           f"accessors by the JavaBeans rules and writes Locale as language tag")
            done.setdefault("config", []).append(rel(target, root))
    if done != (state.get("jackson2_json") or {}):
        write_state(root, jackson2_json=done)
    return changes, todo


_CSRF_HANDLER_METHOD = """
    /**
     * Added by spring-migrate: CSRF handling of Spring Security 5 for the cookie token repository - the token is loaded on
     * every request (so the XSRF-TOKEN cookie is always there for JavaScript clients) and compared as sent. Spring Security 6
     * creates the token lazily and expects it masked against BREACH, so clients that send the cookie value back got 403.
     */
    private static CsrfTokenRequestAttributeHandler security5CsrfTokenHandler() {
        CsrfTokenRequestAttributeHandler handler = new CsrfTokenRequestAttributeHandler();
        handler.setCsrfRequestAttributeName(null);
        return handler;
    }
"""


def fix_security_csrf_cookie(root: Path) -> tuple[list[str], list[str]]:
    """CookieCsrfTokenRepository (JavaScript clients read the XSRF-TOKEN cookie and send it in X-XSRF-TOKEN): Spring
    Security 6 sets the cookie only once something reads the token and accepts only the masked value - the POST of an SPA
    gets 403 (verified on Boot 2.7 / 3.5 / 4.1 over HTTP). The migration guide's opt-out restores Security 5: a
    CsrfTokenRequestAttributeHandler with no request attribute name. Only for rules written for Security 5."""
    changes, todo = [], []
    srcs = [p for p in java_sources(root, main_only=True)]
    if not any("CookieCsrfTokenRepository" in (read(p) or "") for p in srcs) \
            or not _base_matches(root, r"WebSecurityConfigurerAdapter|\.authorizeRequests\s*\(|javax\.servlet"):
        return changes, todo
    state = read_state(root)
    done = set(state.get("security_csrf_handlers") or [])
    for p in srcs:
        t = read(p) or ""
        if ".csrfTokenRepository" not in t.replace(" ", "") or "csrfTokenRequestHandler" in t or "ServerHttpSecurity" in t \
                or "security5CsrfTokenHandler" in t or rel(p, root) in done:
            continue                                # done, or removed on purpose after an earlier run
        mask = java_code_mask(t)
        edits = []
        for m in re.finditer(r"\.\s*csrfTokenRepository\s*\(", mask):
            depth, j = 1, m.end()
            while j < len(mask) and depth:
                depth += {"(": 1, ")": -1}.get(mask[j], 0)
                j += 1
            if depth or "HttpSession" in t[m.end():j]:
                continue
            line_start = mask.rfind("\n", 0, m.start()) + 1
            own_line = not mask[line_start:m.start()].strip()
            edits.append((j, ("\n" + mask[line_start:m.start()] if own_line else "") + ".csrfTokenRequestHandler(security5CsrfTokenHandler())"))
        if not edits:
            continue
        new = t
        for at, text in sorted(edits, reverse=True):
            new = new[:at] + text + new[at:]
        end = java_code_mask(new).rstrip().rfind("}")
        new = new[:end].rstrip("\n") + "\n" + _CSRF_HANDLER_METHOD + new[end:]
        new = add_import(new, "org.springframework.security.web.csrf.CsrfTokenRequestAttributeHandler")
        write_file(p, new)
        done.add(rel(p, root))
        changes.append(f"{rel(p, root)}: CSRF token handler of Spring Security 5 for the cookie repository (Security 6 sets the "
                       f"XSRF-TOKEN cookie lazily and expects a masked token - JavaScript clients got 403)")
    if done != set(state.get("security_csrf_handlers") or []):
        write_state(root, security_csrf_handlers=sorted(done))
    return changes, todo


_HANDLE_ERROR_RX = re.compile(r"(protected|public)(\s+)void\s+handleError\s*\(\s*((?:final\s+)?)ClientHttpResponse\s+(\w+)\s*,"
                              r"\s*(?:final\s+)?HttpStatus\s+(\w+)\s*\)")


def _extend_super_calls(text: str, extra: str) -> str:
    """Two-argument handleError(a, b) calls (super., this. or unqualified) -> handleError(a, b, <extra>).
    Declarations and other arities stay."""
    out, i = [], 0
    for mm in re.finditer(r"(?:\bsuper\s*\.\s*|\bthis\s*\.\s*|(?<![\w.$]))handleError\s*\(", text):
        if mm.start() < i:
            continue
        before = text[:mm.start()].rstrip()
        if not mm.group(0).startswith(("super", "this")) and re.search(r"[\w$>\]]$", before) and not before.endswith("return"):
            continue                                           # a declaration: `void handleError(`
        k = mm.end() - 1
        e = balanced(text, k)
        if e == -1:
            break
        if len(split_top_level(text[k + 1:e])) == 2:
            out.append(text[i:e] + ", " + extra)
            i = e
    out.append(text[i:])
    return "".join(out)


def fix_response_error_handler(root: Path) -> list[str]:
    """DefaultResponseErrorHandler.handleError(ClientHttpResponse, HttpStatus) is gone (Spring 6):
    handleError(ClientHttpResponse, HttpStatusCode, URI, HttpMethod). Two-argument super calls get the new arguments."""
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"extends\s+(?:[\w.]+\.)?DefaultResponseErrorHandler\b", t) or not _HANDLE_ERROR_RX.search(t):
            continue
        new, pos = t, 0
        while True:
            m = _HANDLE_ERROR_RX.search(new, pos)
            if not m:
                break
            ob = new.find("{", m.end())
            cb = balanced(new, ob, "{", "}") if ob != -1 else -1
            if cb == -1:
                break
            body = new[ob + 1:cb]
            resp, status = m.group(4), m.group(5)
            url = "url" if not re.search(r"\burl\b", body) else "requestUrl"
            meth = "method" if not re.search(r"\bmethod\b", body) else "requestMethod"
            # HttpStatus-only API in the body (series(), getReasonPhrase(), constants): keep a local HttpStatus
            rest = re.sub(r"handleError\s*\([^;]*\)", "", body)
            rest = re.sub(rf"\b{status}\s*\.\s*(?:value|is\dxx\w*|isError|isSameCodeAs)\s*\(", "", rest)
            needs_local = re.search(rf"\b{status}\b", rest) is not None
            pname = next((n for n in ("httpStatusCode", "statusCodeValue", status + "Code") if not re.search(rf"\b{n}\b", body)),
                         status + "Code") if needs_local else status
            body = _extend_super_calls(body, f"{url}, {meth}")
            ind = re.search(r"\n([ \t]+)\S", body)
            local = (f"\n{ind.group(1) if ind else '        '}HttpStatus {status} = HttpStatus.valueOf({pname}.value());"
                     if needs_local else "")
            header = (f"{m.group(1)}{m.group(2)}void handleError({m.group(3)}ClientHttpResponse {resp}, HttpStatusCode {pname}, "
                      f"URI {url}, HttpMethod {meth})")
            new = new[:m.start()] + header + new[m.end():ob + 1] + local + body + new[cb:]
            pos = m.start() + len(header)
        new = _extend_super_calls(new, "null, null")      # calls in other methods: no request URL/method there
        for imp in ("org.springframework.http.HttpStatusCode", "org.springframework.http.HttpMethod", "java.net.URI"):
            new = add_import(new, imp)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: DefaultResponseErrorHandler.handleError(response, HttpStatus) -> "
                           f"handleError(response, HttpStatusCode, URI, HttpMethod)")
    return changes


def fix_httpclient5_checked(root: Path) -> list[str]:
    """HttpClient 5's EntityUtils.toString throws the checked ParseException (unchecked in 4.x). Route calls through a
    helper that rethrows it as IOException, which callers of the 4.x API already handle."""
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if "org.apache.hc.core5.http.io.entity.EntityUtils" not in t or "EntityUtils.toString(" not in t or "ParseException" in t:
            continue
        arities = set()
        def sub(m):
            k = m.end() - 1
            e = balanced(t, k)
            args = split_top_level(t[k + 1:e])
            arities.add("1" if len(args) == 1 else ("charset" if re.search(r"Charset|StandardCharsets", args[1]) else "string"))
            return "entityToString("
        new = re.sub(r"(?<![\w.])EntityUtils\.toString\s*\(", sub, t)
        helpers = []
        for a in sorted(arities):
            params, call = {"1": ("org.apache.hc.core5.http.HttpEntity entity", "entity"),
                            "charset": ("org.apache.hc.core5.http.HttpEntity entity, java.nio.charset.Charset charset", "entity, charset"),
                            "string": ("org.apache.hc.core5.http.HttpEntity entity, String charset", "entity, charset")}[a]
            helpers.append(f"\n    /** Added by spring-migrate: HttpClient 5 made ParseException checked; HttpClient 4 callers expect IOException. */\n"
                           f"    private static String entityToString({params}) throws java.io.IOException {{\n"
                           f"        try {{\n            return EntityUtils.toString({call});\n"
                           f"        }} catch (org.apache.hc.core5.http.ParseException e) {{\n            throw new java.io.IOException(e);\n        }}\n    }}\n")
        last = new.rstrip().rfind("}")
        new = new[:last].rstrip("\n") + "\n" + "".join(helpers) + new[last:]
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: HttpClient 5 checked ParseException handled (EntityUtils.toString helper)")
    return changes


def fix_boot4_aspectj(root: Path, stage_rev: str | None) -> list[str]:
    """Boot 4 replaced spring-boot-starter-aop with spring-boot-starter-aspectj; the OpenRewrite 4.0 recipe removes the old
    starter without adding the new one, which silently disables @Aspect / Resilience4j / @Retryable annotations."""
    changes = []
    aop_rx = r"@Aspect\b|io\.github\.resilience4j\.\w+\.annotation|@EnableAspectJAutoProxy|@Retryable"
    for bf in build_files(root):
        t = read(bf) or ""
        mod = bf.parent
        # per module: in a multi-module build only the modules whose own code needs AOP get the starter
        needs_aop = "<packaging>pom</packaging>" not in t and any(
            re.search(aop_rx, read(p) or "") for p in java_sources(mod, main_only=True) if module_of(p, root) == mod)
        had = "spring-boot-starter-aop" in t
        if stage_rev and not had:
            r = subprocess.run(["git", "show", f"{stage_rev}:{rel(bf, root)}"], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
            had = r.returncode == 0 and "spring-boot-starter-aop" in r.stdout
        if not (had or (needs_aop and "spring-boot-starter" in t)):
            continue
        new = re.sub(r"spring-boot-starter-aop\b", "spring-boot-starter-aspectj", t)
        new = build_add_dep(bf, new, "org.springframework.boot", "spring-boot-starter-aspectj")
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: spring-boot-starter-aop -> spring-boot-starter-aspectj (Boot 4; keeps @Aspect/Resilience4j annotations working)")
    return changes


UNDERTOW_TO_TOMCAT = {  # server.undertow.<key> -> server.tomcat.<key>
    "threads.worker": "threads.max", "worker-threads": "threads.max", "accesslog.enabled": "accesslog.enabled",
    "accesslog.dir": "accesslog.directory", "accesslog.pattern": "accesslog.pattern", "accesslog.prefix": "accesslog.prefix",
    "accesslog.suffix": "accesslog.suffix", "accesslog.rotate": "accesslog.rotate", "url-charset": "uri-encoding",
    "max-parameters": "max-parameter-count", "no-request-timeout": "keep-alive-timeout",
}


def fix_boot4_undertow(root: Path) -> tuple[list[str], list[str]]:
    """Boot 4 has no Undertow support (Undertow does not implement Servlet 6.1): the app moves to Tomcat, Boot's default -
    the Undertow starter and the Tomcat exclusion go, server.undertow.* settings with a Tomcat counterpart are carried over."""
    changes, todo = [], []
    gone = lambda g, a: a == "spring-boot-starter-undertow"
    for bf in build_files(root):
        t = read(bf) or ""
        if "spring-boot-starter-undertow" not in t:
            continue
        new, removed = build_remove_deps(bf, t, gone)
        if bf.name == "pom.xml":
            new = re.sub(r"[ \t]*<exclusion>\s*<groupId>org\.springframework\.boot</groupId>\s*<artifactId>spring-boot-starter-tomcat"
                         r"</artifactId>\s*</exclusion>[ \t]*\r?\n?", "", new)
            new = re.sub(r"[ \t]*<exclusions>\s*</exclusions>[ \t]*\r?\n?", "", new)
        else:
            new = re.sub(r"^[ \t]*(?:all\*\.)?exclude\b[^\n]*spring-boot-starter-tomcat[^\n]*\n", "", new, flags=re.M)
            new = re.sub(r"(\))[ \t]*\{\s*\}", r"\1", new)  # implementation(...) { } left empty
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: Undertow -> Tomcat ({', '.join(removed) or 'spring-boot-starter-undertow'} and the "
                           f"Tomcat exclusion removed) - Boot 4 has no Undertow support")
    if not changes:
        return changes, todo
    for f in config_files(root):
        c = ConfigFile(f)
        dropped = []
        for e in c.keys_matching(r"server\.undertow\."):
            sub = e["key"][len("server.undertow."):]
            doc = c.remove(e["key"])
            target = UNDERTOW_TO_TOMCAT.get(sub)
            if target and c.get("server.tomcat." + target) is None:
                c.put("server.tomcat." + target, e["value"], doc=doc or 0)
            elif not target:
                dropped.append(f"{e['key']}={e['value']}")
        if c.save():
            changes.append(f"{rel(f, root)}: server.undertow.* -> server.tomcat.* where Tomcat has the same setting")
        if dropped:
            todo.append(f"{rel(f, root)}: removed Undertow settings without a Tomcat counterpart ({', '.join(dropped)}) - "
                        "set the Tomcat equivalent if you relied on one (e.g. a request size limit)")
    for p in java_sources(root):
        s = read(p) or ""
        names = sorted(set(re.findall(r"\b(Undertow\w*|io\.undertow\.\w+)", re.sub(r"^\s*import\s.*$", "", java_code_mask(s), flags=re.M))))
        if names or re.search(r"^\s*import\s+(?:static\s+)?(?:io\.undertow\.|org\.springframework\.boot\.\S*\.undertow\.)", s, re.M):
            todo.append(f"{rel(p, root)}: uses Undertow ({', '.join(names) or 'imports'}) - Boot 4 runs on Tomcat (or Jetty): "
                        "port it to a WebServerFactoryCustomizer<TomcatServletWebServerFactory>")
    return changes, todo

# ---- springdoc: keep code and dependency on the same line (1.x Boot 2, 2.x Boot 3, 3.x Boot 4) -------------------
SPRINGDOC_V2_CLASSES = {  # springdoc 1.x -> 2.x
    "org.springdoc.core.GroupedOpenApi": "org.springdoc.core.models.GroupedOpenApi",
    "org.springdoc.core.SpringDocUtils": "org.springdoc.core.utils.SpringDocUtils",
    "org.springdoc.core.Constants": "org.springdoc.core.utils.Constants",
    "org.springdoc.core.SpringDocConfigProperties": "org.springdoc.core.properties.SpringDocConfigProperties",
    "org.springdoc.core.SwaggerUiConfigProperties": "org.springdoc.core.properties.SwaggerUiConfigProperties",
    "org.springdoc.core.SwaggerUiConfigParameters": "org.springdoc.core.properties.SwaggerUiConfigParameters",
    "org.springdoc.core.SwaggerUiOAuthProperties": "org.springdoc.core.properties.SwaggerUiOAuthProperties",
    "org.springdoc.core.GenericResponseService": "org.springdoc.core.service.GenericResponseService",
    "org.springdoc.core.OperationService": "org.springdoc.core.service.OperationService",
    "org.springdoc.core.AbstractRequestService": "org.springdoc.core.service.AbstractRequestService",
    "org.springdoc.core.customizers.OpenApiCustomiser": "org.springdoc.core.customizers.OpenApiCustomizer",
}
SPRINGDOC_V2_NAMES = {"OpenApiCustomiser": "OpenApiCustomizer", "addOpenApiCustomiser": "addOpenApiCustomizer"}
SPRINGDOC_V2_ARTIFACTS = {  # springdoc 1.x artifact -> 2.x artifact (None: merged into springdoc-openapi-starter-common)
    "springdoc-openapi-ui": "springdoc-openapi-starter-webmvc-ui", "springdoc-openapi-webmvc-core": "springdoc-openapi-starter-webmvc-api",
    "springdoc-openapi-webflux-ui": "springdoc-openapi-starter-webflux-ui", "springdoc-openapi-webflux-core": "springdoc-openapi-starter-webflux-api",
    "springdoc-openapi-common": "springdoc-openapi-starter-common", "springdoc-openapi-security": None, "springdoc-openapi-data-rest": None,
    "springdoc-openapi-kotlin": None, "springdoc-openapi-hateoas": None,
}
SPRINGDOC_LINE = {"2": ("1", "springdoc-openapi-common", "1.8", "1.8.0"), "3": ("2", "springdoc-openapi-starter-common", "2.8", "2.8.17"),
                  "4": ("3", "springdoc-openapi-starter-common", "3.0", "3.0.3")}


def cm_springdoc_inline_versions(root: Path) -> tuple[list[str], list[str]]:
    """Before the Boot 3.5 recipes: springdoc 1.x artifacts whose version comes from a property get the value inline.
    OpenRewrite's springdoc upgrade bumps such a property to 2.x but leaves the 1.x artifact name, which has no 2.x
    release. fix_springdoc renames and upgrades the artifact afterwards and puts the property back."""
    changes = []
    poms = [p for p in build_files(root) if p.name == "pom.xml"]
    props = {}
    for p in poms:
        props.update(_pom_props(read(p) or ""))
    for p in poms:
        t = read(p) or ""
        def inline(m):
            blk = m.group(0)
            if _first_tag(blk, "groupId") != "org.springdoc" or _first_tag(blk, "artifactId") not in SPRINGDOC_V2_ARTIFACTS:
                return blk
            v = _first_tag(blk, "version")
            pm = re.fullmatch(r"\$\{([\w.\-]+)\}", v or "")
            if not pm or not props.get(pm.group(1)):
                return blk
            return blk.replace(f"<version>{v}</version>", f"<version>{props[pm.group(1)]}</version><!--spring-migrate:{pm.group(1)}-->")
        new = re.sub(r"<dependency>(?:(?!<dependency>).)*?</dependency>", inline, t, flags=re.S)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: springdoc 1.x version inlined for the upgrade (property restored afterwards)")
    return changes, []


def fix_springdoc(root: Path, boot_line: str) -> list[str]:
    """OpenRewrite moves springdoc code to 2.x packages already in the Boot 2.7 stage, and only upgrades springdoc
    dependencies that carry their own version - not one managed in a root <dependencyManagement> (often via a property)
    or by a company parent/BOM. Then the code and the springdoc jar do not match ("package org.springdoc.core.models
    does not exist"). Align both to the springdoc line of this stage's Boot version."""
    changes = []
    poms = [p for p in build_files(root) if p.name == "pom.xml"]
    texts = {p: read(p) or "" for p in poms}
    if not any("<groupId>org.springdoc</groupId>" in t for t in texts.values()):
        return []
    major, ref_artifact, line, fallback = SPRINGDOC_LINE[boot_line.split(".")[0]]
    want = latest_patch("org.springdoc", ref_artifact, line, fallback)
    v2 = major != "1"
    props_to_set: dict[str, str] = {}
    unversioned: set[str] = set()
    managed_here: set[str] = set()
    for p, t in texts.items():
        new = t
        if v2:
            def rename(m):
                blk = m.group(0)
                a = _first_tag(blk, "artifactId")
                if _first_tag(blk, "groupId") != "org.springdoc" or a not in SPRINGDOC_V2_ARTIFACTS:
                    return blk
                to = SPRINGDOC_V2_ARTIFACTS[a]
                if to is None:
                    return ""      # merged into springdoc 2's common module
                return blk.replace(f"<artifactId>{a}</artifactId>", f"<artifactId>{to}</artifactId>")
            new = re.sub(r"[ \t]*<dependency>(?:(?!<dependency>).)*?</dependency>[ \t]*\r?\n?", rename, new, flags=re.S)
        dm_spans = [m.span() for m in re.finditer(r"<dependencyManagement>.*?</dependencyManagement>", new, re.S)]
        for m in re.finditer(r"<dependency>((?:(?!<dependency>).)*?)</dependency>", new, re.S):
            blk = m.group(1)
            if _first_tag(blk, "groupId") != "org.springdoc":
                continue
            a, ver = _first_tag(blk, "artifactId"), _first_tag(blk, "version")
            if any(x <= m.start() < y for x, y in dm_spans):
                managed_here.add(a)
            if not ver:
                unversioned.add(a)
            elif ver.startswith("${"):
                props_to_set[ver[2:-1]] = want
        def setver(m):
            blk = m.group(0)
            if _first_tag(blk, "groupId") != "org.springdoc":
                return blk
            ver = _first_tag(blk, "version")
            if ver and not ver.startswith("${") and ver.split(".")[0] != major:
                return blk.replace(f"<version>{ver}</version>", f"<version>{want}</version>")
            return blk
        new = re.sub(r"<dependency>(?:(?!<dependency>).)*?</dependency>", setver, new, flags=re.S)
        texts[p] = new
    for prop, v in props_to_set.items():
        for p, t in texts.items():
            m = re.search(r"<" + re.escape(prop) + r">([^<]*)</" + re.escape(prop) + r">", t)
            if m and m.group(1).split(".")[0] != major:
                texts[p] = t.replace(m.group(0), f"<{prop}>{v}</{prop}>")
    # versions that come from outside the build (company parent / BOM): pin them in the top POM
    outside = sorted(unversioned - managed_here)
    top = root / "pom.xml" if (root / "pom.xml").exists() else (poms[0] if poms else None)
    if outside and top:
        t = texts[top]
        for a in outside:
            if a in (SPRINGDOC_V2_ARTIFACTS if v2 else {}) and SPRINGDOC_V2_ARTIFACTS.get(a) is None:
                continue
            dep = (f"      <dependency>\n        <groupId>org.springdoc</groupId>\n        <artifactId>{a}</artifactId>\n"
                   f"        <version>{want}</version>\n      </dependency>\n")
            mm = re.search(r"<dependencyManagement>\s*<dependencies>[ \t]*\n?", t)
            if mm:
                t = t[:mm.end()] + ("" if t[mm.end() - 1] == "\n" else "\n") + dep + t[mm.end():]
            else:
                block = f"  <dependencyManagement>\n    <dependencies>\n{dep}    </dependencies>\n  </dependencyManagement>\n"
                anchor = _top_level(t, "dependencies") or _top_level(t, "build")
                pos = anchor.start() if anchor else t.rindex("</project>")
                t = t[:pos] + block + t[pos:]
        texts[top] = t
    # put back the version properties that cm_springdoc_inline_versions inlined
    for p, t in list(texts.items()):
        for m in list(re.finditer(r"<version>([^<]*)</version><!--spring-migrate:([\w.\-]+)-->", t)):
            prop = m.group(2)
            t = t.replace(m.group(0), f"<version>${{{prop}}}</version>")
            for q in texts:
                qt = t if q == p else texts[q]
                pm = re.search(r"<" + re.escape(prop) + r">([^<]*)</" + re.escape(prop) + r">", qt)
                if pm:
                    nv = want if v2 or pm.group(1).split(".")[0] != major else pm.group(1)
                    qt = qt.replace(pm.group(0), f"<{prop}>{nv}</{prop}>")
                    if q == p:
                        t = qt
                    else:
                        texts[q] = qt
        texts[p] = t
    for p, t in texts.items():
        if write_if_changed(p, read(p) or "", t):
            changes.append(f"{rel(p, root)}: springdoc -> {want} (Boot {boot_line} line; artifacts/managed versions aligned)")
    # code: the class names of the same springdoc line
    for p in java_sources(root):
        t = read(p) or ""
        if "org.springdoc" not in t:
            continue
        new = t
        pairs = list(SPRINGDOC_V2_CLASSES.items()) if v2 else [(b, a) for a, b in SPRINGDOC_V2_CLASSES.items()]
        for a, b in sorted(pairs, key=lambda x: -len(x[0])):
            new = re.sub(re.escape(a) + r"\b", b, new)
        names = SPRINGDOC_V2_NAMES.items() if v2 else [(b, a) for a, b in SPRINGDOC_V2_NAMES.items()]
        for a, b in names:
            new = re.sub(r"\b" + a + r"\b", b, new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: springdoc classes -> springdoc {major}.x names")
    return changes


# ---- javax-era JAXB / JAX-WS tooling -> Jakarta successors (Boot 3+) -------------------------------------------
JAXB_ARTIFACTS = {  # (old group, old artifact) -> (new group, new artifact, version line, fallback)
    ("org.jvnet.jaxb2_commons", "jaxb2-basics-runtime"): ("org.jvnet.jaxb", "jaxb-plugins-runtime", "4.0", "4.0.16"),
    ("org.jvnet.jaxb2_commons", "jaxb2-basics"): ("org.jvnet.jaxb", "jaxb-plugins", "4.0", "4.0.16"),
    ("org.jvnet.jaxb2_commons", "jaxb2-value-constructor"): ("org.jvnet.jaxb", "jaxb-plugins", "4.0", "4.0.16"),
    ("org.jvnet.jaxb2_commons", "jaxb2-basics-tools"): ("org.jvnet.jaxb", "jaxb-plugins-tools", "4.0", "4.0.16"),
    ("org.jvnet.jaxb2.maven2", "maven-jaxb2-plugin"): ("org.jvnet.jaxb", "jaxb-maven-plugin", "4.0", "4.0.16"),
    ("org.jvnet.jaxb2.maven2", "maven-jaxb22-plugin"): ("org.jvnet.jaxb", "jaxb-maven-plugin", "4.0", "4.0.16"),
    ("org.jvnet.jaxb2.maven2", "maven-jaxb23-plugin"): ("org.jvnet.jaxb", "jaxb-maven-plugin", "4.0", "4.0.16"),
    ("org.codehaus.mojo", "jaxws-maven-plugin"): ("com.sun.xml.ws", "jaxws-maven-plugin", "4.0", "4.0.5"),
    ("com.sun.xml.ws", "jaxws-maven-plugin"): ("com.sun.xml.ws", "jaxws-maven-plugin", "4.0", "4.0.5"),
}
# jaxb2-basics 1.x/2.x "...2" interfaces became the plain names in org.jvnet.jaxb 4.x
JAXB_RUNTIME_RENAMES = {n + "2": n for n in ("ToString", "Equals", "HashCode", "CopyTo", "MergeFrom", "ToStringStrategy",
                                              "EqualsStrategy", "HashCodeStrategy", "CopyStrategy", "MergeStrategy")}


def fix_jaxb_tooling(root: Path) -> tuple[list[str], list[str]]:
    """jaxb2-basics, maven-jaxb2-plugin and jaxws-maven-plugin < 4 generate/expect javax.xml.bind - Boot 3 is Jakarta."""
    changes, todo = [], []
    for bf in build_files(root):
        if bf.name != "pom.xml":
            continue
        t = read(bf) or ""
        if not re.search(r"jaxb2|jaxws-maven-plugin", t):
            continue
        new = t
        seen_in_block: set = set()
        def swap(m):
            blk = m.group(0)
            body = re.sub(r"<(dependencies|executions|configuration|exclusions)>.*?</\1>", "", blk, flags=re.S)
            g, a, v = _first_tag(body, "groupId"), _first_tag(body, "artifactId"), _first_tag(body, "version")
            target = JAXB_ARTIFACTS.get((g, a))
            if not target:
                return blk
            ng, na, line, fb = target
            if (ng, na) == (g, a) and v and not v.startswith("${") and vtuple(v)[0] >= 4:
                return blk
            want = latest_patch(ng, na, line, fb)
            out = blk.replace(f"<groupId>{g}</groupId>", f"<groupId>{ng}</groupId>", 1).replace(f"<artifactId>{a}</artifactId>", f"<artifactId>{na}</artifactId>", 1)
            if v:
                out = out.replace(f"<version>{v}</version>", f"<version>{want}</version>", 1)
            else:  # managed elsewhere until now; the renamed artifact needs its own version
                out = out.replace(f"<artifactId>{na}</artifactId>", f"<artifactId>{na}</artifactId><version>{want}</version>", 1)
            return out
        for tag in ("plugin", "dependency"):
            new = re.sub(r"<(" + tag + r")>(?:(?!<" + tag + r">).)*?</" + tag + r">", swap, new, flags=re.S)
        # jaxb2-basics + jaxb2-value-constructor both became jaxb-plugins: keep one per <dependencies> block
        def dedupe(m):
            blk, kept, seen = m.group(0), [], set()
            def one(d):
                key = (_first_tag(d.group(0), "groupId"), _first_tag(d.group(0), "artifactId"))
                if key[0] == "org.jvnet.jaxb" and key in seen:
                    return ""
                seen.add(key)
                return d.group(0)
            return re.sub(r"[ \t]*<dependency>(?:(?!<dependency>).)*?</dependency>[ \t]*\r?\n?", one, blk, flags=re.S)
        new = re.sub(r"<dependencies>.*?</dependencies>", dedupe, new, flags=re.S)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: javax-era JAXB/JAX-WS tooling -> Jakarta successors (org.jvnet.jaxb 4.x, jaxws-maven-plugin 4.x)")
    for p in walk(root):
        t = read(p)
        if not t:
            continue
        new = t
        if p.suffix in (".java", ".kt") and "org.jvnet.jaxb2_commons" in t:
            new = re.sub(r"\borg\.jvnet\.jaxb2_commons\.", "org.jvnet.jaxb.", new)
            for a, b in JAXB_RUNTIME_RENAMES.items():
                new = re.sub(r"\b" + a + r"\b", b, new)
        elif p.suffix in (".xjb", ".xml", ".wsdl", ".xsd") and p.name != "pom.xml" and re.search(
                r"http://java\.sun\.com/xml/ns/(?:jaxb|jaxws)|https://jakarta\.ee/xml/ns/jaxb/xjc", t):
            # Jakarta moved the JAXB and JAX-WS customization namespaces. The XJC extension namespace (xjc:javaType,
            # xjc:simple, ...) is RI-specific and did NOT move - wsimport/xjc reject https://jakarta.ee/xml/ns/jaxb/xjc.
            new = new.replace("https://jakarta.ee/xml/ns/jaxb/xjc", "http://java.sun.com/xml/ns/jaxb/xjc")  # repair earlier runs
            new = re.sub(r"http://java\.sun\.com/xml/ns/jaxb(?=[\"'])", "https://jakarta.ee/xml/ns/jaxb", new)
            new = re.sub(r"http://java\.sun\.com/xml/ns/jaxws(?=[\"'])", "https://jakarta.ee/xml/ns/jaxws", new)
            if re.search(r"https://jakarta\.ee/xml/ns/jax(?:b|ws)[\"']", new):
                # customization version 2.x -> 3.0 on every bindings element (JAXB and JAX-WS files) and on jaxb:version
                # attributes of inline customizations (<xs:schema jaxb:version="2.1"> in a WSDL/XSD)
                new = re.sub(r'(<(?:\w+:)?bindings\b[^>]*?\b(?:\w+:)?version=")2\.\d(")', r"\g<1>3.0\g<2>", new)
                new = re.sub(r'(\b\w+:version=")2\.\d(")', lambda m: m.group(0) if not re.search(r"jaxb", m.group(1)) else m.group(1) + "3.0" + m.group(2), new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: JAXB {'runtime classes' if p.suffix in ('.java', '.kt') else 'binding namespace'} -> Jakarta")
    if changes:
        todo.append("JAXB/JAX-WS code generation now uses the Jakarta tool chain (org.jvnet.jaxb 4.x / jaxws-maven-plugin 4.x): "
                    "compare the generated classes once (plugin options like -Xequals/-XtoString/-Xvalue-constructor keep their names)")
    return changes, todo


def boot_managed_versions(boot_version: str, local_repo: Path) -> dict:
    """{(groupId, artifactId): version} managed directly by spring-boot-dependencies (from the local repository)."""
    pom = local_repo / "org/springframework/boot/spring-boot-dependencies" / boot_version / f"spring-boot-dependencies-{boot_version}.pom"
    text = read(pom) if pom.exists() else None
    if not text:
        return {}
    props = _pom_props(text)
    dm = re.search(r"<dependencyManagement>(.*?)</dependencyManagement>", text, re.S)
    out = {}
    for d in re.finditer(r"<dependency>(.*?)</dependency>", dm.group(1) if dm else "", re.S):
        b = d.group(1)
        if "<scope>import</scope>" in b:
            continue
        v = _resolve_prop(_first_tag(b, "version"), props)
        if v and "${" not in v:
            out[(_first_tag(b, "groupId"), _first_tag(b, "artifactId"))] = v
    return out


def fix_downgraded_boot_managed(root: Path, boot_version: str | None, local_repo: Path) -> tuple[list[str], list[str]]:
    """Explicit versions OLDER than what Spring Boot manages (e.g. logback-classic 1.2.x, slf4j-api 1.7.x left from Boot 2)
    override Boot 3/4's versions and mix two generations of a library (AbstractMethodError, NoSuchMethodError ...).
    Remove them from dependencies/<dependencyManagement> so Boot's version applies; set plugin dependencies (which Boot's
    management does not reach) to Boot's version."""
    changes, todo = [], []
    managed = boot_managed_versions(boot_version, local_repo) if boot_version else {}
    if not managed:
        return [], []
    props = {}
    for bf in build_files(root):
        if bf.name == "pom.xml":
            props.update(_pom_props(read(bf) or ""))
    for bf in build_files(root):
        if bf.name != "pom.xml":
            continue
        t = read(bf) or ""
        plugin_spans = [m.span() for m in re.finditer(r"<plugin>.*?</plugin>", t, re.S)]
        edits = []
        for m in re.finditer(r"<dependency>((?:(?!<dependency>).)*?)</dependency>", t, re.S):
            b = m.group(1).split("<exclusions>")[0]
            key = (_first_tag(b, "groupId"), _first_tag(b, "artifactId"))
            raw = _first_tag(b, "version")
            if key not in managed or not raw:
                continue
            v = _resolve_prop(raw, props)
            if "${" in v or vtuple(v)[:2] >= vtuple(managed[key])[:2]:
                continue
            in_plugin = any(a <= m.start() < z for a, z in plugin_spans)
            blk = m.group(0)
            if in_plugin:
                new_blk = blk.replace(f"<version>{raw}</version>", f"<version>{managed[key]}</version>", 1)
                what = f"set to Boot's {managed[key]} (plugin dependency)"
            else:
                new_blk = re.sub(r"\s*<version>" + re.escape(raw) + r"</version>", "", blk, count=1)
                what = f"version removed, Boot manages {managed[key]}"
            edits.append((m.start(), m.end(), new_blk, f"{key[0]}:{key[1]} {v}: {what}"))
        new = t
        for a, z, blk, msg in sorted(edits, reverse=True):
            new = new[:a] + blk + new[z:]
            changes.append(f"{rel(bf, root)}: {msg}")
        if edits:
            write_if_changed(bf, t, new)
    if changes:
        todo.append("Explicit versions older than Spring Boot's were dropped (they mixed Boot 2 and Boot 3 jars): " +
                    "; ".join(c.split(": ", 1)[1] for c in changes[:6]))
    return changes, todo


# Hibernate 5 internals that moved in Hibernate 6 (verified against hibernate-core 6.6 and 7.4; OpenRewrite does not map them)
HIBERNATE6_TYPES = {
    "org.hibernate.query.spi.NativeQueryImplementor": "org.hibernate.query.sql.spi.NativeQueryImplementor",
    "org.hibernate.query.internal.NativeQueryImpl": "org.hibernate.query.sql.internal.NativeQueryImpl",
    "org.hibernate.query.internal.QueryImpl": "org.hibernate.query.sqm.internal.QuerySqmImpl",
    "org.hibernate.query.internal.AbstractProducedQuery": "org.hibernate.query.spi.AbstractQuery",
}


def fix_hibernate6_types(root: Path) -> list[str]:
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if "org.hibernate.query" not in t:
            continue
        new = t
        for a, b in HIBERNATE6_TYPES.items():
            new = re.sub(re.escape(a) + r"\b", b, new)
        new = re.sub(r"\bAbstractProducedQuery\b", "AbstractQuery", new) if "org.hibernate.query.spi.AbstractQuery" in new else new
        new = re.sub(r"\bQueryImpl\b", "QuerySqmImpl", new) if "org.hibernate.query.sqm.internal.QuerySqmImpl" in new else new
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: Hibernate 5 internal query classes -> their Hibernate 6 packages")
    return changes


def _effective_java_levels(root: Path, exe: str, extra: list[str], env: dict) -> list[int]:
    """Java levels the compiler gets per module (maven-compiler-plugin release/source, from the effective POM)."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "e.xml"
        code, _ = _effective_pom(root, exe, extra, env, out)
        text = read(out) if out.exists() else ""
    levels = []
    for pm in re.finditer(r"<plugin>(?:(?!<plugin>).)*?<artifactId>maven-compiler-plugin</artifactId>(.*?)</plugin>", text or "", re.S):
        conf = re.search(r"<configuration>(.*?)</configuration>", pm.group(1), re.S)
        c = conf.group(1) if conf else ""
        v = _first_tag(c, "release") or _first_tag(c, "source")
        m = re.match(r"(?:1\.)?(\d+)", v or "")
        if m:
            levels.append(int(m.group(1)))
    for m in re.finditer(r"<maven\.compiler\.(?:release|source)>(?:1\.)?(\d+)</maven\.compiler\.(?:release|source)>", text or ""):
        levels.append(int(m.group(1)))
    return levels


def fix_java_level(root: Path, java: int, exe: str, extra: list[str], env: dict) -> list[str]:
    """OpenRewrite's Java upgrade only edits the project's own POMs. When the Java level comes from a (company) parent,
    the code is rewritten for the new Java (e.g. pattern switches) but still compiled at the old one. Set it in the
    top POM, and override a fixed <release>/<source> of the compiler plugin if the parent hard-codes one."""
    top = root / "pom.xml"
    if not top.exists():
        return []
    levels = _effective_java_levels(root, exe, extra, env)
    if not levels or min(levels) >= java:
        return []
    changes = []
    t = read(top) or ""
    new = pom_set_property(t, "java.version", str(java))
    for prop in ("maven.compiler.release", "maven.compiler.source", "maven.compiler.target"):
        if f"<{prop}>" in new or prop == "maven.compiler.release":
            new = pom_set_property(new, prop, str(java))
    if write_if_changed(top, t, new):
        changes.append(f"pom.xml: Java level {min(levels)} (inherited) -> {java} (java.version / maven.compiler.release)")
    if min(_effective_java_levels(root, exe, extra, env) or [java]) < java:
        t = read(top) or ""
        plugin = ("      <plugin>\n        <groupId>org.apache.maven.plugins</groupId>\n        <artifactId>maven-compiler-plugin</artifactId>\n"
                  "        <configuration>\n          <release>${maven.compiler.release}</release>\n        </configuration>\n      </plugin>\n")
        if "<artifactId>maven-compiler-plugin</artifactId>" not in re.sub(r"<pluginManagement>.*?</pluginManagement>", "", t, flags=re.S):
            pl = _top_level(t, "build")
            if pl:
                m = re.search(r"<build>(?:(?!</build>).)*?<plugins>[ \t]*\n?", t[pl.start():], re.S)
                if m and "<pluginManagement>" not in t[pl.start():pl.start() + m.end()]:
                    pos = pl.start() + m.end()
                    new = t[:pos] + ("" if t[pos - 1] == "\n" else "\n") + plugin + t[pos:]
                else:
                    end = t.index("</build>", pl.start())
                    new = t[:end] + "    <plugins>\n" + plugin + "    </plugins>\n  " + t[end:]
            else:
                pos = t.rindex("</project>")
                new = t[:pos] + "  <build>\n    <plugins>\n" + plugin + "    </plugins>\n  </build>\n" + t[pos:]
            if write_if_changed(top, t, new):
                changes.append(f"pom.xml: maven-compiler-plugin <release> overridden to {java} (the parent hard-codes a lower level)")
    return changes


_BOOT_PARENT = ("org.springframework.boot", "spring-boot-starter-parent")


def _parameters_from_boot_parent(root: Path) -> bool:
    """Every POM of the build inherits from spring-boot-starter-parent (directly or through a POM of the build) and none
    switches the flag off: Boot's parent compiles with -parameters, nothing to check."""
    poms = {p: read(p) or "" for p in build_files(root) if p.name == "pom.xml"}
    own = {pom_coords(t) for t in poms.values()}
    for t in poms.values():
        pm = re.search(r"<parent>(.*?)</parent>", t, re.S)
        par = (_first_tag(pm.group(1), "groupId"), _first_tag(pm.group(1), "artifactId")) if pm else None
        if par != _BOOT_PARENT and par not in own or re.search(r"<parameters>\s*false|<maven\.compiler\.parameters>\s*false", t):
            return False
    return bool(poms)


def _modules_without_parameters(root: Path, exe: str, extra: list[str], env: dict) -> list[tuple[Path, str]] | None:
    """(module dir, compiler plugin version) of each module with Java sources that javac does not compile with
    -parameters, from the effective POM; None when Maven cannot produce it."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "e.xml"
        code, _ = _effective_pom(root, exe, extra, env, out)
        text = read(out) if out.exists() else ""
    if code != 0 or not text:
        return None
    missing = []
    for pj in re.finditer(r"<project\b[^>]*>(.*?)</project>", text, re.S):
        body = pj.group(1)
        src = _first_tag(body, "sourceDirectory")
        if _first_tag(body, "packaging") == "pom" or not src or not any(Path(src).rglob("*.java")):
            continue
        plugins = re.sub(r"<pluginManagement>.*?</pluginManagement>", "", body, flags=re.S)
        cm = re.search(r"<plugin>(?:(?!<plugin>).)*?<artifactId>maven-compiler-plugin</artifactId>(.*?)</plugin>", plugins, re.S)
        conf = cm.group(1) if cm else ""
        ver = _first_tag(conf, "version") or ""
        on = re.search(r"<parameters>\s*true\s*</parameters>|<arg>\s*-parameters\s*</arg>|<compilerArgument>[^<]*-parameters", conf) \
            or (not re.search(r"<parameters>", conf) and (not ver or vtuple(ver) >= (3, 6, 2))      # the property needs 3.6.2+
                and re.search(r"<maven\.compiler\.parameters>\s*true\s*<", body))
        if not on:
            missing.append((Path(src).parent.parent.parent, ver))
    return missing


def fix_parameter_names(root: Path, exe: str, extra: list[str], env: dict) -> tuple[list[str], list[str]]:
    """Spring Framework 6.1 (Boot 3.2+) no longer reads parameter names from the debug information of the class files.
    Built without javac's -parameters, an application fails where Spring needs them: injection by parameter name
    (NoUniqueBeanDefinitionException at startup), @RequestParam/@PathVariable without a name (500), SpEL #names in
    @Cacheable/@PreAuthorize, @Query :names without @Param (verified on Boot 2.7 / 3.5 / 4.1). Boot's starter parent
    sets the flag; builds on a company parent or the Boot BOM get maven.compiler.parameters=true, the property of the
    maven-compiler-plugin flag."""
    changes, todo = [], []
    if not (root / "pom.xml").exists() or _parameters_from_boot_parent(root):
        return changes, todo
    missing = _modules_without_parameters(root, exe, extra, env)
    if not missing:
        return changes, todo
    targets = [root / "pom.xml"]
    for attempt in range(2):
        for pom in targets:
            t = read(pom) or ""
            if re.search(r"<parameters>\s*false|<maven\.compiler\.parameters>\s*false", t):
                continue                                    # switched off on purpose in this POM - reported below
            new = pom_set_property(t, "maven.compiler.parameters", "true")
            if write_if_changed(pom, t, new):
                changes.append(f"{rel(pom, root)}: javac -parameters on (maven.compiler.parameters) - Spring Framework 6.1+ "
                               f"needs parameter names in the class files: injection by parameter name, @RequestParam/"
                               f"@PathVariable without a name, SpEL #names and @Query :names failed without it")
        missing = _modules_without_parameters(root, exe, extra, env) or []
        targets = [d / "pom.xml" for d, v in missing if (not v or vtuple(v) >= (3, 6, 2))         # modules outside the
                   and (d / "pom.xml").exists() and (d / "pom.xml") not in targets]                # top POM's inheritance
        if not targets:
            break
    for d, v in missing:
        why = (f"maven-compiler-plugin {v} predates the `parameters` option (3.6.2) - upgrade it or add `-parameters` to "
               f"<compilerArgs>" if v and vtuple(v) < (3, 6, 2) else "the compiler configuration switches `parameters` off")
        todo.append(f"{rel(d / 'pom.xml', root) if d != root else 'pom.xml'}: javac still runs without -parameters ({why}); "
                    f"Spring Framework 6.1+ cannot resolve parameter names (injection by name, @RequestParam without a "
                    f"name, SpEL #names) - enable it")
    return changes, todo


# ---- strict gate: the project's real CI verification, separate from the ground-truth build -----------------------------
_CI_FILES = (".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml", "bitbucket-pipelines.yml", ".travis.yml", "Makefile")
_CI_PROFILE_SKIP = re.compile(r"deploy|release|docker|sonar|publish|native|jib|helm|sign|gpg|site|it$|integration|e2e", re.I)
_CI_POM_PROFILE = re.compile(r"^(?:ci|strict|checks?|verify|quality|qa|enforce|enforcer|static-analysis)$", re.I)


def ci_profiles(root: Path) -> list[str]:
    """Maven profiles the project's CI builds with (from CI definitions; else a 'ci'/'strict'/'quality'-style profile in
    the POMs). Deployment/release profiles are left out - they need credentials, not verification."""
    files = [root / f for f in _CI_FILES if (root / f).exists()] + [p for p in root.glob("Jenkinsfile*")]
    for d in (".github/workflows", ".circleci"):
        if (root / d).is_dir():
            files += [p for p in (root / d).iterdir() if p.suffix in (".yml", ".yaml")]
    found = []
    for f in files:
        for line in (read(f) or "").splitlines():
            if not re.search(r"\bmvnw?\b|\bmaven\b", line):
                continue
            for m in re.finditer(r"(?:\s-P\s*|--activate-profiles[= ])([\w.,!\-]+)", line):
                for prof in m.group(1).split(","):
                    if prof and not prof.startswith("!") and not _CI_PROFILE_SKIP.search(prof) and prof not in found:
                        found.append(prof)
    if found:
        return found
    for bf in build_files(root):
        if bf.name == "pom.xml":
            for pid in re.findall(r"<profile>\s*<id>([\w.\-]+)</id>", read(bf) or ""):
                if _CI_POM_PROFILE.match(pid) and pid not in found:
                    found.append(pid)
    return found


_UPPER_BOUND_RX = re.compile(r"Require upper bound dependencies error for ([\w.\-]+):([\w.\-]+):([\w.\-]+)")


def parse_enforcer_failures(log_text: str) -> tuple[dict, list]:
    """RequireUpperBoundDeps -> {(g, a): highest version seen}; BanDuplicateClasses -> [(artifacts, classes)]."""
    text = re.sub(r"(?m)^\[(?:ERROR|WARNING|WARN|INFO)\] ?", "", log_text)
    upper = {}
    for m in _UPPER_BOUND_RX.finditer(text):
        g, a = m.group(1), m.group(2)
        nxt = _UPPER_BOUND_RX.search(text, m.end())
        block = text[m.start():nxt.start() if nxt else min(len(text), m.end() + 4000)]
        vers = re.findall(rf"\b{re.escape(g)}:{re.escape(a)}:(?:jar:)?(\d[\w.\-]*)", block)
        if vers:
            best = max(vers, key=vtuple)
            if (g, a) not in upper or vtuple(best) > vtuple(upper[(g, a)]):
                upper[(g, a)] = best
    dups = []
    for m in re.finditer(r"Found in:\s*\n((?:[ \t]+[\w.\-]+:[\w.\-]+:[^\n]*\n)+)\s*Duplicate classes:\s*\n((?:[ \t]+\S+\.class[ \t]*\n?)+)", text):
        arts = [tuple(l.strip().split(":")[:2]) for l in m.group(1).strip().splitlines()]
        classes = [l.strip() for l in m.group(2).strip().splitlines()]
        dups.append((arts, classes))
    return upper, dups


def _parent_chain(root: Path, local_repo: Path) -> list[str]:
    """Texts of the inherited POMs (parent, its parent, ...) from the local repository."""
    out, t = [], read(root / "pom.xml") or ""
    for _ in range(12):
        pm = re.search(r"<parent>(.*?)</parent>", t, re.S)
        if not pm:
            break
        g, a, v = (_first_tag(pm.group(1), x) for x in ("groupId", "artifactId", "version"))
        if not (g and a and v):
            break
        p = local_repo / Path(*g.split(".")) / a / v / f"{a}-{v}.pom"
        t = read(p) if p.exists() else None
        if not t:
            break
        out.append(t)
    return out


def _section(text: str, tag: str) -> tuple[int, int] | None:
    """Span of the top-level <tag>...</tag> section."""
    m = _top_level(text, tag)
    if not m:
        return None
    e = text.find(f"</{tag}>", m.start())
    return (m.start(), e + len(tag) + 3) if e != -1 else None


def pom_manage_version(text: str, g: str, a: str, v: str) -> str:
    """Explicit <dependencyManagement> entry (wins over inherited and imported management)."""
    for m in re.finditer(r"<dependency>((?:(?!<dependency>).)*?)</dependency>", text, re.S):
        b = m.group(1)
        dm = _section(text, "dependencyManagement")
        if dm and dm[0] < m.start() < dm[1] and _first_tag(b, "groupId") == g and _first_tag(b, "artifactId") == a \
                and _first_tag(b, "scope") != "import":
            old = _first_tag(b, "version")
            nb = b.replace(f"<version>{old}</version>", f"<version>{v}</version>", 1) if old else \
                b.replace(f"<artifactId>{a}</artifactId>", f"<artifactId>{a}</artifactId>\n        <version>{v}</version>", 1)
            return text[:m.start(1)] + nb + text[m.end(1):]
    dep = (f"      <dependency>\n        <groupId>{g}</groupId>\n        <artifactId>{a}</artifactId>\n"
           f"        <version>{v}</version>\n      </dependency>\n")
    m = re.search(r"<dependencyManagement>\s*<dependencies>[ \t]*\n?", text)
    if m:
        return text[:m.end()] + ("" if text[m.end() - 1] == "\n" else "\n") + dep + text[m.end():]
    block = f"  <dependencyManagement>\n    <dependencies>\n{dep}    </dependencies>\n  </dependencyManagement>\n"
    anchor = _top_level(text, "dependencies") or _top_level(text, "build")
    pos = anchor.start() if anchor else text.rindex("</project>")
    return text[:pos] + block + text[pos:]


def fix_enforcer_failures(root: Path, log: Path, local_repo: Path) -> tuple[list[str], list[str]]:
    """Fix what the strict gate's enforcer rules report:
    - RequireUpperBoundDeps: align on the highest version, through the mechanism the parent uses (its version property,
      when an inherited POM manages the artifact with ${prop}), else an explicit <dependencyManagement> entry;
    - BanDuplicateClasses: an exclusion in the rule (ignoreClasses for the API artifact), not a version bump."""
    changes, todo = [], []
    upper, dups = parse_enforcer_failures(read(log) or "")
    top = root / "pom.xml"
    if not top.exists() or not (upper or dups):
        return changes, todo
    t = read(top) or ""
    new = t
    chain = _parent_chain(root, local_repo)
    for (g, a), v in sorted(upper.items()):
        prop = None
        for ptxt in [t] + chain:
            dm = _section(ptxt, "dependencyManagement")
            for m in re.finditer(r"<dependency>((?:(?!<dependency>).)*?)</dependency>", ptxt[dm[0]:dm[1]] if dm else "", re.S):
                b = m.group(1)
                if _first_tag(b, "groupId") == g and _first_tag(b, "artifactId") == a:
                    pv = re.fullmatch(r"\$\{([\w.\-]+)\}", _first_tag(b, "version") or "")
                    prop = pv.group(1) if pv else None
                    break
            if prop:
                break
        if prop:
            new = pom_set_property(new, prop, v)
            changes.append(f"pom.xml: {g}:{a} aligned on {v} via <{prop}> (the property the parent manages it with)")
        else:
            new = pom_manage_version(new, g, a, v)
            changes.append(f"pom.xml: {g}:{a} aligned on {v} (<dependencyManagement>; RequireUpperBoundDeps)")
    for arts, classes in dups:
        api = next((x for x in arts if x[1].endswith("-api") or x[0].startswith(("jakarta.", "javax."))), None)
        if not api:
            todo.append(f"duplicate classes in {' and '.join(':'.join(x) for x in arts)} ({classes[0]} ...) - exclude one of them "
                        f"or add it to the banDuplicateClasses ignores")
            continue
        pkgs = sorted({c.rsplit("/", 1)[0].replace("/", ".") for c in classes})
        prefix = os.path.commonprefix(pkgs).rstrip(".")
        prefix = prefix if prefix.count(".") >= 1 else pkgs[0]
        ignore = f"{prefix}.*"
        entry = (f"<dependency><groupId>{api[0]}</groupId><artifactId>{api[1]}</artifactId>"
                 f"<ignoreClasses><ignoreClass>{ignore}</ignoreClass></ignoreClasses></dependency>")
        rule_pom = next((bf for bf in build_files(root) if bf.name == "pom.xml" and "<banDuplicateClasses" in (read(bf) or "")), None)
        if rule_pom is None:
            todo.append(f"duplicate classes {ignore} in {' and '.join(':'.join(x) for x in arts)} (an embedded container and a "
                        f"separately declared API): add to the banDuplicateClasses rule (configured in a parent): {entry}")
            continue
        rt = read(rule_pom) if rule_pom != top else new
        if f"<artifactId>{api[1]}</artifactId><ignoreClasses>" in rt or ignore in rt:
            continue
        bm = re.search(r"<banDuplicateClasses>(.*?)</banDuplicateClasses>", rt, re.S)
        if not bm:
            continue
        body = bm.group(1)
        if re.search(r"<dependencies>", body):
            nb = re.sub(r"<dependencies>", "<dependencies>\n" + entry, body, count=1)
        else:
            nb = body.rstrip() + f"\n<dependencies>{entry}</dependencies>\n"
        rt2 = rt[:bm.start(1)] + nb + rt[bm.end(1):]
        if rule_pom == top:
            new = rt2
        else:
            write_file(rule_pom, rt2)
        changes.append(f"{rel(rule_pom, root)}: banDuplicateClasses ignores {ignore} from {api[0]}:{api[1]} "
                       f"(also embedded in {', '.join(':'.join(x) for x in arts if x != api)})")
    write_if_changed(top, t, new)
    return changes, todo


def run_strict_gate(root: Path, builder, key: str, profiles: list[str], no_git: bool, local_repo: Path) -> tuple[bool, Path, list, list]:
    """The project's own verification (its CI profiles, enforcer rules, quality plugins - nothing skipped), after the
    ground-truth build passed. Tests already ran there. Enforcer findings with a mechanical fix are fixed and re-checked."""
    changes_all, todo_all = [], []
    if builder.tool != "maven":
        return True, Path(), [], []
    cmd = [builder.exe, "-B", "-ntp", "verify", "-DskipTests"] + ([f"-P{','.join(profiles)}"] if profiles else [])
    cmd = cmd + [x for x in builder.extra if x not in QUALITY_SKIP]
    for rnd in range(3):
        log = builder.log_dir / f"{key}-strict{rnd or ''}-build.log"
        if run(cmd, root, log, builder.env, label=f"strict gate ({key})") == 0:
            return True, log, changes_all, todo_all
        changes, todo = fix_enforcer_failures(root, log, local_repo)
        todo_all += [t for t in todo if t not in todo_all]
        if not changes:
            return False, log, changes_all, todo_all
        changes_all += changes
        for c in changes:
            say(f"  strict-gate fix: {c}")
        if not no_git:
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", f"chore(migration): dependency convergence for the strict build ({key})")
    return False, log, changes_all, todo_all


# ---- runtime checks: placeholders, beans and profiles only fail at context refresh, never at compile -------------------
SMOKE_CLASS = "SpringMigrateContextSmokeTest"
_ENV_PROBLEM_RX = re.compile(r"Connection refused|Communications link failure|UnknownHostException|SQLNonTransientConnectionException|"
                             r"Failed to obtain JDBC Connection|Unable to (?:obtain|open) (?:JDBC )?[Cc]onnection|ERRORCODE=-4499|"
                             r"SQLCODE=-30081|password authentication failed|Access denied for user|No route to host|"
                             r"Connection timed out|ORA-12541|ORA-01017|Login failed for user")
_PLACEHOLDER_RX = re.compile(r"Could not resolve placeholder '([^'$]+)' in (?:value|string value)")
_MISSING_BEAN_RX = re.compile(r"required a bean of type '([\w.$]+)' that could not be found|No qualifying bean of type '([\w.$]+)' available")


def boot_apps(root: Path) -> list[tuple[Path, str, Path]]:
    """(module dir, package, application class) of every @SpringBootApplication in main sources."""
    out = []
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if re.search(r"@(?:[\w.]+\.)?SpringBootApplication\b", t):
            pm = re.search(r"^\s*package\s+([\w.]+)\s*;", t, re.M)
            out.append((module_of(p, root), pm.group(1) if pm else "", p))
    return out


def boot_metadata_defaults(classpath: list[str]) -> dict:
    """Property name -> default value from the configuration metadata of the jars (Boot and libraries)."""
    import zipfile
    out = {}
    for e in classpath:
        if not e.endswith(".jar") or not os.path.exists(e):
            continue
        try:
            with zipfile.ZipFile(e) as z:
                for n in ("META-INF/spring-configuration-metadata.json", "META-INF/additional-spring-configuration-metadata.json"):
                    if n in z.namelist():
                        try:
                            data = json.loads(z.read(n).decode("utf-8"))
                        except ValueError:
                            continue
                        for prop in data.get("properties", []):
                            if "defaultValue" in prop and prop.get("name"):
                                dv = prop["defaultValue"]
                                dv = ",".join(map(str, dv)) if isinstance(dv, list) else (str(dv).lower() if isinstance(dv, bool) else str(dv))
                                out.setdefault(prop["name"], dv)
        except (OSError, zipfile.BadZipFile):
            continue
    return out


def _relaxed(key: str) -> str:
    return re.sub(r"[-_]", "", key.lower())


def project_config_keys(root: Path) -> dict:
    """relaxed key -> (key, value) over every main config file (all profiles)."""
    out = {}
    for f in config_files(root, include_test=False):
        for e in ConfigFile(f).entries():
            out.setdefault(_relaxed(e["key"]), (e["key"], e.get("value")))
    return out


# framework defaults applied in code (no metadata defaultValue): a @Value without default fails although Boot would bind these
KNOWN_DEFAULTS = {"spring.batch.jdbc.table-prefix": "BATCH_", "spring.batch.table-prefix": "BATCH_",
                  "spring.jpa.properties.hibernate.default_schema": None, "server.servlet.context-path": "",
                  "spring.application.name": "application"}


def _derive_value(key: str, configured: dict, defaults: dict) -> tuple[str | None, str]:
    """Value for a required placeholder: the project's own setting under another key first (a custom table prefix or
    schema must win over a framework default), then the configuration metadata default, then known framework defaults."""
    last = _relaxed(key.rsplit(".", 1)[-1])
    same = {kv[0]: kv[1] for k, kv in configured.items() if k.rsplit(".", 1)[-1] == last and kv[1] not in (None, "")}
    if len(set(same.values())) == 1:
        k, v = next(iter(same.items()))
        return v, f"derived from the existing {k} (same setting under another key)"
    for name, dv in defaults.items():
        if _relaxed(name) == _relaxed(key):
            return dv, f"the default of {name} (a binding default, never an Environment value before)"
    kd = KNOWN_DEFAULTS.get(key)
    if kd is not None:
        return kd, "the framework's built-in default (applied in code, so the placeholder never resolved to it)"
    return None, ""


def jar_placeholders(jar: Path) -> set:
    """${...} placeholders without a default that the jar's classes and resources read."""
    import zipfile
    out = set()
    try:
        with zipfile.ZipFile(jar) as z:
            for n in z.namelist():
                if n.endswith((".class", ".xml", ".properties")):
                    for m in re.finditer(rb"\$\{([A-Za-z][\w.\-\[\]]*)\}", z.read(n)):
                        out.add(m.group(1).decode("ascii", "replace"))
    except (OSError, zipfile.BadZipFile):
        pass
    return out


def new_required_placeholders(root: Path, dep_plan: dict, line: str, local_repo: Path, classpath: list[str]) -> tuple[list[str], list[str]]:
    """Placeholders (without default) that an upgraded company library reads and its previous version did not, which the
    project does not set: added with Boot's default / a value derived from existing config, else reported as blocking."""
    changes, todo = [], []
    if not dep_plan:
        return changes, todo
    configured = project_config_keys(root)
    defaults = None
    apps = boot_apps(root)
    for d in dep_plan.get("dependencies", []):
        new_v, old_v = d.get("upgrades", {}).get(line), d.get("current")
        if not new_v or new_v == old_v or ":" not in d.get("coordinate", ""):
            continue
        g, a = d["coordinate"].split(":")[:2]
        jar = lambda v: local_repo / Path(*g.split(".")) / a / v / f"{a}-{v}.jar"
        if not (jar(new_v).exists() and jar(old_v).exists()):
            continue
        added = jar_placeholders(jar(new_v)) - jar_placeholders(jar(old_v))
        for key in sorted(k for k in added if _relaxed(k) not in configured):
            defaults = defaults if defaults is not None else boot_metadata_defaults(classpath)
            value, why = _derive_value(key, configured, defaults)
            if value is None or not apps:
                todo.append(f"BLOCKING: {g}:{a} {new_v} reads ${{{key}}} without a default ({old_v} did not) and the project does "
                            f"not set it - the context will fail with 'Could not resolve placeholder'. Set {key} in application.properties")
                continue
            for mod, _, _ in apps:
                cf = main_config(root, mod) or ConfigFile(mod / "src/main/resources/application.properties")
                cf.put(key, value, comment=f"spring-migrate: {g}:{a} {new_v} reads ${{{key}}} without a default; {why}")
                if cf.save():
                    changes.append(f"{rel(cf.path, root)}: {key}={value} ({a} {new_v} requires it; {why})")
            configured[_relaxed(key)] = (key, value)
    return changes, todo


def _active_profiles(root: Path, extra: list[str]) -> list[str]:
    prof = list(extra)
    for f in config_files(root, include_test=False):
        if re.match(r"(application|bootstrap)\.(properties|ya?ml)$", f.name):
            cf = ConfigFile(f)
            for k in ("spring.profiles.active", "spring.profiles.include", "spring.profiles.default"):
                v = cf.get(k)
                for p_ in re.split(r"[,\s]+", str(v or "")):
                    if p_ and p_ not in prof:
                        prof.append(p_)
    return prof


def find_bean_definitions(root: Path, bean_type: str, classpath: list[str]) -> list[tuple[str, list[str]]]:
    """Where a bean of this type is declared (source @Bean methods/components and library classes), with the
    @Profile values that gate each declaration."""
    import zipfile
    simple = bean_type.rsplit(".", 1)[-1].split("$")[-1]
    out = []
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if simple not in t:
            continue
        cls_prof = re.findall(r"@Profile\s*\(\s*(?:value\s*=\s*)?\{?([^)}]*)\}?\s*\)(?=(?:\s*@[\w.]+(?:\([^)]*\))?)*\s*(?:public\s+|final\s+|abstract\s+)*class\b)", t)
        hits = list(re.finditer(rf"((?:@[\w.]+(?:\s*\([^)]*\))?\s*)*)(?:public\s+|protected\s+)?(?:static\s+)?{simple}(?:<[^>]*>)?\s+\w+\s*\(", t))
        hits = [h for h in hits if "@Bean" in h.group(1)]
        decl = re.search(rf"\bclass\s+\w+[^{{]*\b(?:implements|extends)\b[^{{]*\b{simple}\b", t)
        if hits or (decl and re.search(r"@(?:Component|Service|Repository|Configuration)\b", t)):
            profs = []
            for h in hits:
                profs += re.findall(r"@Profile\s*\(\s*(?:value\s*=\s*)?\{?([^)}]*)\}?", h.group(1))
            profs += cls_prof
            names = sorted({x.strip().strip('"') for pr in profs for x in pr.split(",") if x.strip()})
            out.append((rel(p, root), names))
    internal = bean_type.replace(".", "/").encode()
    profile_desc = b"Lorg/springframework/context/annotation/Profile;"
    candidates = []
    for e in classpath:
        if not e.endswith(".jar") or not os.path.exists(e):
            continue
        try:
            with zipfile.ZipFile(e) as z:
                for n in z.namelist():
                    if n.endswith(".class"):
                        data = z.read(n)
                        if internal in data and (b")L" + internal + b";") in data:
                            candidates.append((e, n[:-6].replace("/", "."), profile_desc in data))
        except (OSError, zipfile.BadZipFile):
            continue
    for jar, cls, gated in candidates[:25]:
        names = []
        if gated:
            r = subprocess.run(["javap", "-v", "-cp", jar, cls], capture_output=True, text=True, errors="replace")
            for pm in re.finditer(r"annotation\.Profile\(\s*value=\[([^\]]*)\]", r.stdout):
                names += [x.strip().strip('"') for x in pm.group(1).split(",") if x.strip()]
        out.append((f"{Path(jar).name}: {cls}", sorted(set(names))))
    return out


def diagnose_context_failure(root: Path, text: str, classpath: list[str], profiles: list[str]) -> tuple[list[str], list[str], bool]:
    """(fixes, blocking items, environment problem). Fixes: required placeholders with a known value."""
    changes, todo = [], []
    configured = project_config_keys(root)
    defaults = None
    for key in sorted(set(_PLACEHOLDER_RX.findall(text))):
        if _relaxed(key) in configured:
            continue                 # set by now (an earlier fix): this failure text is from before it
        defaults = defaults if defaults is not None else boot_metadata_defaults(classpath)
        value, why = _derive_value(key, configured, defaults)
        if value is None:
            todo.append(f"BLOCKING: the context needs property {key} (read with ${{{key}}} and no default, typically by an "
                        f"upgraded library's @Value) - set it in application.properties")
            continue
        for mod, _, _ in boot_apps(root):
            cf = main_config(root, mod) or ConfigFile(mod / "src/main/resources/application.properties")
            cf.put(key, value, comment=f"spring-migrate: required at startup (${{{key}}} has no default); {why}")
            if cf.save():
                changes.append(f"{rel(cf.path, root)}: {key}={value} ({why})")
    for m in _MISSING_BEAN_RX.finditer(text):
        bean = m.group(1) or m.group(2)
        if any(bean in t for t in todo):
            continue
        defs = find_bean_definitions(root, bean, classpath)
        active = _active_profiles(root, profiles)
        gated = [(w, p) for w, p in defs if p]
        if not defs:
            todo.append(f"BLOCKING: no bean of type {bean} is declared anywhere (project or libraries) - an upgraded library "
                        f"now requires it as a collaborator; declare a @Bean of that type")
        elif gated and not any(not p or set(p) & set(active) for _, p in defs):
            where = "; ".join(f"{w} under @Profile({', '.join(p)})" for w, p in gated[:4])
            need = sorted({x for _, p in gated for x in p if not x.startswith("!")})
            todo.append(f"BLOCKING: bean {bean} is only declared under a profile that is not active (active: "
                        f"{', '.join(active) or 'none'}): {where}. @Profile also applies to @Import-ed classes - activate it, e.g. "
                        f"spring.profiles.include={need[0] if need else '<profile>'} (or spring.profiles.group), or declare the bean "
                        f"for the active profiles")
        else:
            todo.append(f"BLOCKING: bean {bean} could not be found although it is declared ({'; '.join(w for w, _ in defs[:3])}) - "
                        f"check @Conditional*/component scanning for it")
    env = bool(_ENV_PROBLEM_RX.search(text)) and not changes and not todo
    return changes, todo, env


def run_context_smoke(root: Path, builder, key: str, profiles: list[str], no_git: bool) -> tuple[bool | None, list, list]:
    """Load each application's context once (a temporary @SpringBootTest), diagnose what fails and fix what has a
    single right value (missing placeholders). Returns (ok or None when it could not run, changes, todo)."""
    changes_all, todo_all, ok_all = [], [], True
    if builder.tool != "maven":
        return None, [], []
    apps = boot_apps(root)
    if not apps:
        say("  smoke: no @SpringBootApplication in the main sources - nothing to start (context smoke test skipped)")
        return None, [], []
    for mod, pkg, app in apps:
        builds = reactor_text(root, module_build_file(mod)) if module_build_file(mod) else ""
        if not re.search(r"spring-boot-starter-test|spring-boot-test\b", builds):
            todo_all.append(f"{rel(app, root)}: no spring-boot-starter-test in this module - add it so placeholder and missing-bean "
                            f"problems show up in a build (the context smoke test could not run)")
            continue
        test_dir = mod / "src/test/java" / Path(*pkg.split(".")) if pkg else mod / "src/test/java"
        test = test_dir / f"{SMOKE_CLASS}.java"
        prof = ", ".join(f'"{p_}"' for p_ in profiles)
        src = ((f"package {pkg};\n\n" if pkg else "") +
               "import org.junit.jupiter.api.Test;\nimport org.springframework.boot.test.context.SpringBootTest;\n" +
               ("import org.springframework.test.context.ActiveProfiles;\n" if profiles else "") +
               "\n/** Temporary context-load check written by spring-migrate; removed after the run. */\n@SpringBootTest\n" +
               (f"@ActiveProfiles({{{prof}}})\n" if profiles else "") +
               f"class {SMOKE_CLASS} {{\n  @Test\n  void contextLoads() {{\n  }}\n}}\n")
        mod_rel = rel(mod, root)
        cmd = [builder.exe, "-B", "-ntp", "test", f"-Dtest={SMOKE_CLASS}", "-Dsurefire.failIfNoSpecifiedTests=false",
               "-DfailIfNoTests=false"] + ([] if mod_rel in (".", "") else ["-pl", mod_rel, "-am"]) + QUALITY_SKIP + builder.extra
        for rnd in range(3):
            log = builder.log_dir / f"{key}-smoke-{mod.name}{rnd or ''}.log"
            log.unlink(missing_ok=True)
            for old in (mod / "target/surefire-reports").glob(f"*{SMOKE_CLASS}*") if (mod / "target/surefire-reports").is_dir() else []:
                old.unlink()
            test_dir.mkdir(parents=True, exist_ok=True)
            write_file(test, src)
            try:
                code = run(cmd, root, log, builder.env, idle=min(IDLE_TIMEOUT, SMOKE_IDLE_TIMEOUT) if IDLE_TIMEOUT else 0,
                           label=f"context smoke test ({mod.name})")
            finally:
                test.unlink(missing_ok=True)
            reports = " ".join(read(f) or "" for f in (mod / "target/surefire-reports").glob(f"*{SMOKE_CLASS}*")) \
                if (mod / "target/surefire-reports").is_dir() else ""
            if code == 0:
                say(f"  smoke: {rel(app, root)} - application context loads")
                break
            text = (read(log) or "") + "\n" + reports
            changes, todo, env = diagnose_context_failure(root, text, builder.test_classpath(), profiles)
            todo_all += [t for t in todo if t not in todo_all]
            if env:
                todo_all.append(f"{rel(app, root)}: the context smoke test could not reach an external system (database, broker...) "
                                f"- not a migration error; re-run with a reachable environment or --smoke-profiles <test profile> "
                                f"(log: {log})")
                break
            if not changes:
                ok_all = False
                if not todo:
                    todo_all.append(f"BLOCKING: {rel(app, root)}: the application context does not start - see {log}")
                break
            changes_all += changes
            for c in changes:
                say(f"  smoke fix: {c}")
            if not no_git:
                git(root, "add", "-A")
                git(root, "commit", "-q", "-m", f"chore(migration): properties the context requires ({key})")
        else:
            ok_all = False
    return ok_all, changes_all, todo_all


# ---- wiring guard: a stage must never silently drop class-level wiring (entity scan, component scan, imports, ...) ----
# Annotations whose loss changes the application context without a compile error. Deliberately not the ones the
# migration removes on purpose (@EnableBatchProcessing, @EnableHystrix, @EnableResourceServer, @EnableSwagger2, ...).
WIRING_ANNOTATIONS = re.compile(r"^(?:EntityScan|ComponentScans?|Import|ImportResource|ImportAutoConfiguration|PropertySources?|"
                                r"Enable\w*Repositories|EnableTransactionManagement|EnableConfigurationProperties|"
                                r"ConfigurationPropertiesScan|EnableScheduling|EnableAsync|EnableCaching|EnableAspectJAutoProxy|"
                                r"EnableJpaAuditing|EnableRetry|EnableKafka|EnableRabbit|EnableJms|ServletComponentScan)$")
# kept alongside them when a class has to be restored: they scope the wiring
COMPANION_ANNOTATIONS = re.compile(r"^(?:Configuration|AutoConfiguration|Profile|Conditional\w*|Order|AutoConfigure(?:Before|After|Order))$")
_ANNO = r"@[\w.]+(?:\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))?"
_CLASS_DECL_RX = re.compile(r"((?:" + _ANNO + r"\s*)+)((?:(?:public|protected|private|static|final|abstract)\s+)*)(class|interface)\s+(\w+)")


def _annotations(block: str) -> list[tuple[str, str]]:
    return [(m.group(0).split("(")[0].strip()[1:].rsplit(".", 1)[-1], m.group(0).strip()) for m in re.finditer(_ANNO, block)]


def wiring_snapshot(root: Path) -> dict:
    """{(package, class, outer class or None): {"file", "annos": [(name, text)], "imports": {simple: fqcn}, "static"}}
    for every Java class that carries wiring annotations."""
    snap = {}
    for p in java_sources(root):
        t = read(p) or ""
        if "@" not in t:
            continue
        pkg = (re.search(r"^\s*package\s+([\w.]+)\s*;", t, re.M) or [None, ""])[1]
        imports = {i.rsplit(".", 1)[-1]: i for i in java_imports(t) if not i.endswith("*")}
        body = re.sub(r'"(?:\\.|[^"\\])*"', '""', t)
        top = None
        for m in _CLASS_DECL_RX.finditer(t):
            annos = _annotations(m.group(1))
            depth = body[:m.start()].count("{") - body[:m.start()].count("}")
            outer = top if depth > 0 else None
            if depth == 0:
                top = m.group(4)
            if any(WIRING_ANNOTATIONS.match(n) for n, _ in annos):
                snap[(pkg, m.group(4), outer)] = {"file": rel(p, root), "annos": annos, "imports": imports,
                                                  "static": "static" in m.group(2)}
    return snap


def guard_wiring(root: Path, before: dict) -> tuple[list[str], list[str]]:
    """Compare class-level wiring with the stage start. A class that lost a wiring annotation (or was deleted with it) is
    restored member-free: same name, its wiring and scoping annotations, nothing else - so entity scans, component scans
    and imports survive a recipe that removed the class for one obsolete member."""
    after = wiring_snapshot(root)
    present = {(n, txt.replace(" ", "")) for v in after.values() for n, txt in v["annos"]}
    changes, todo = [], []
    for key, old in before.items():
        pkg, cls, outer = key
        new = after.get(key)
        lost = [(n, txt) for n, txt in old["annos"] if WIRING_ANNOTATIONS.match(n)
                and not (new and any(n2 == n for n2, _ in new["annos"]))
                and (n, txt.replace(" ", "")) not in present]         # moved elsewhere on purpose: fine
        if not lost:
            continue
        keep = [txt for n, txt in old["annos"] if WIRING_ANNOTATIONS.match(n) or COMPANION_ANNOTATIONS.match(n)]
        names = {n for n, _ in old["annos"]}
        f = root / old["file"]
        cur = read(f) if f.exists() else None
        marker = f"// restored by spring-migrate: this stage removed {cls} and with it {', '.join('@' + n for n, _ in lost)}"
        needed = [fq for s, fq in old["imports"].items()
                  if any(re.search(rf"\b{re.escape(s)}\b", k) for k in keep)]
        if cur is not None and re.search(rf"\b(?:class|interface)\s+{cls}\b", cur):
            # the class is still there: put the lost annotations back on it
            m = re.search(rf"((?:{_ANNO}\s*)*)((?:(?:public|protected|private|static|final|abstract)\s+)*)(?:class|interface)\s+{cls}\b", cur)
            ind = re.match(r"[ \t]*", cur[cur.rfind("\n", 0, m.start()) + 1:]).group(0)
            add = "".join(f"{txt}\n{ind}" for _, txt in lost)
            new_text = cur[:m.start(2)] + add + cur[m.start(2):]
            for fq in needed:
                new_text = add_import(new_text, fq)
            write_file(f, new_text)
            changes.append(f"{old['file']}: {', '.join('@' + n for n, _ in lost)} restored on {cls} (removed by this stage)")
        elif outer and cur is not None and re.search(rf"\bclass\s+{outer}\b", cur):
            om = re.search(rf"\bclass\s+{outer}\b[^{{]*\{{", cur)
            ob = om.end() - 1
            cb = balanced(cur, ob, "{", "}")
            if cb == -1:
                todo.append(f"{old['file']}: {cls} was removed with {', '.join('@' + n for n, _ in lost)} - restore that wiring")
                continue
            ind = "    "
            mm = re.search(r"\n([ \t]+)\S", cur[ob:cb])
            ind = mm.group(1) if mm else ind
            annos = "".join(f"{ind}{txt}\n" for txt in keep)
            block = f"\n{ind}{marker}\n{annos}{ind}{'static ' if old['static'] or 'Configuration' in names else ''}class {cls} {{\n{ind}}}\n"
            new_text = cur[:cb].rstrip() + "\n" + block + cur[cb:]
            for fq in needed:
                new_text = add_import(new_text, fq)
            write_file(f, new_text)
            changes.append(f"{old['file']}: nested {cls} restored without members, keeping {', '.join('@' + n for n, _ in lost)} "
                           f"(the stage removed the whole class)")
        else:
            imps = "".join(f"import {fq};\n" for fq in sorted(set(needed)))
            annos = "".join(f"{txt}\n" for txt in keep)
            text = (f"package {pkg};\n\n" if pkg else "") + imps + ("\n" if imps else "") + marker + "\n" + annos + f"public class {cls} {{\n}}\n"
            target = f if not outer else f.parent / f"{cls}.java"
            if target.exists():
                todo.append(f"{old['file']}: {cls} was removed with {', '.join('@' + n for n, _ in lost)} - restore that wiring")
                continue
            write_file(target, text)
            changes.append(f"{rel(target, root)}: {cls} restored without members, keeping {', '.join('@' + n for n, _ in lost)} "
                           f"(the stage deleted the class)")
    return changes, todo


# ---- compile errors with a safe mechanical fix -----------------------------------------------------------------------
_DOMINATED_RX = re.compile(r"\[ERROR\] (/\S+?\.java):\[(\d+),\d+\] (?:this case label is dominated by a preceding case label|"
                           r"diese case-Marke wird von einer vorherigen case-Marke dominiert|"
                           r"[^\n]*(?:dominated|dominiert)[^\n]*)")


def _remove_switch_arm(text: str, line_no: int) -> str | None:
    """Remove the `case ...` arm that starts on line_no (1-based): up to the next case/default label or the switch's end."""
    lines = text.split("\n")
    i = line_no - 1
    if i >= len(lines) or not re.match(r"\s*case\b", lines[i]):
        return None
    ind = len(lines[i]) - len(lines[i].lstrip())

    def braces(l: str) -> int:
        l = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//.*$', "", l)   # ignore braces in literals/comments
        return l.count("{") - l.count("}")
    depth = braces(lines[i])
    j = i + 1
    while j < len(lines):
        l = lines[j]
        cur = len(l) - len(l.lstrip())
        if depth <= 0 and l.strip() and cur <= ind and (re.match(r"\s*(case\b|default\b)", l) or l.strip().startswith("}")):
            break
        depth += braces(l)
        j += 1
    return "\n".join(lines[:i] + lines[j:])


_ERR_HEAD_RX = re.compile(r"^\[ERROR\] ((?:[A-Za-z]:)?[/\\].+?\.java):\[(\d+),(\d+)\] (.*)$")


def is_generated(p: Path, root: Path | None = None) -> bool:
    """Output of a build step (target/, build/, generated-sources): regenerated by a clean build, never edited."""
    try:
        rp = p.resolve().relative_to(root.resolve()) if root else p
    except ValueError:
        rp = p
    dirs = [x.lower() for x in rp.parts[:-1]]
    return any(d in ("target", "build") or d.startswith("generated") or d.endswith("generated") for d in dirs)


def compile_errors(log_text: str) -> list[tuple[str, int, int, str]]:
    """javac errors from a Maven log: (file, line, column, message incl. the indented detail lines), deduplicated."""
    out, seen = [], set()
    lines = log_text.splitlines()
    for i, l in enumerate(lines):
        m = _ERR_HEAD_RX.match(l.strip())
        if not m:
            continue
        detail = []
        for d in lines[i + 1:i + 8]:
            if d.startswith("[") or not d.strip():
                break
            detail.append(d.strip())
        key = (m.group(1), int(m.group(2)), int(m.group(3)))
        if key not in seen:
            seen.add(key)
            out.append((*key, m.group(4) + "\n" + "\n".join(detail)))
    return out


def _offset(text: str, line: int, col: int) -> int | None:
    """Index of javac's (1-based line, 1-based column; tabs expand to multiples of 8) position."""
    lines = text.split("\n")
    if line < 1 or line > len(lines):
        return None
    start = sum(len(x) + 1 for x in lines[:line - 1])
    vis = 0
    for j, ch in enumerate(lines[line - 1]):
        if vis + 1 >= col:
            return start + j
        vis = (vis // 8 + 1) * 8 if ch == "\t" else vis + 1
    return None


def _back_expr(text: str, j: int) -> int:
    """Start of the receiver/call chain that ends right before index j."""
    k = j
    while k > 0:
        c = text[k - 1]
        if c.isalnum() or c in "_$.":
            k -= 1
        elif c in ")]":
            open_ch = "(" if c == ")" else "["
            depth, q = 0, k - 1
            while q >= 0:
                if text[q] == c:
                    depth += 1
                elif text[q] == open_ch:
                    depth -= 1
                    if depth == 0:
                        break
                q -= 1
            if q < 0:
                break
            k = q
        else:
            break
    if re.search(r"\bnew\s+$", text[max(0, k - 10):k]):
        k = text.rfind("new", 0, k)
    return k


def _expr_span(text: str, i: int) -> tuple[int, int] | None:
    """The expression javac points at with an 'incompatible types' error: a method call's '(' or an identifier/field."""
    if i >= len(text):
        return None
    if text[i] == "(":
        e = balanced(text, i)
        return (_back_expr(text, i), e + 1) if e != -1 else None
    if text[i] != "." and i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_$"):
        return None                                   # not at the start of a token: the column does not fit this file
    j = i + 1 if text[i] == "." else i
    m = re.match(r"[A-Za-z_$][\w$]*", text[j:])
    if not m:
        return None
    end = j + m.end()
    while True:
        if end < len(text) and text[end] == "(":
            e = balanced(text, end)
            if e == -1:
                return None
            end = e + 1
        elif end < len(text) and text[end] == "[":
            e = balanced(text, end, "[", "]")
            if e == -1:
                return None
            end = e + 1
        else:
            mm = re.match(r"\.\s*[A-Za-z_$][\w$]*", text[end:])
            if not mm:
                break
            end += mm.end()
    return (_back_expr(text, i) if text[i] == "." else i, end)


def _type_ref(text: str, fqcn: str, imports: set) -> str:
    """Simple name when it is (or can be) imported without a clash, else the FQCN."""
    simple, pkg = fqcn.rsplit(".", 1)[1], fqcn.rsplit(".", 1)[0]
    imps = java_imports(text)
    if fqcn in imps or f"{pkg}.*" in imps or pkg == "java.lang":
        return simple
    if any(x.rsplit(".", 1)[-1] == simple for x in imps) or re.search(rf"\b(?:class|interface|enum|record)\s+{simple}\b", text):
        return fqcn
    imports.add(fqcn)
    return simple


# (from, to) simple names -> wrapper; {e} is the expression; {Date}/{ZoneId}/... are type references
_CONVERSIONS = {
    ("LocalDateTime", "Date"): ("{Date}.from({e}.atZone({ZoneId}.systemDefault()).toInstant())", ("java.util.Date", "java.time.ZoneId")),
    ("LocalDateTime", "Timestamp"): ("{Timestamp}.valueOf({e})", ("java.sql.Timestamp",)),
    ("Date", "LocalDateTime"): ("{LocalDateTime}.ofInstant({e}.toInstant(), {ZoneId}.systemDefault())",
                                ("java.time.LocalDateTime", "java.time.ZoneId")),
    ("HttpStatusCode", "HttpStatus"): ("{HttpStatus}.valueOf({e}.value())", ("org.springframework.http.HttpStatus",)),
    ("Timestamp", "LocalDateTime"): ("{e}.toLocalDateTime()", ()),
    # Boot 3 LiquibaseProperties.getContexts()/getLabelFilter() are lists; SpringLiquibase still takes the joined string
    ("List<String>", "String"): ("{StringUtils}.collectionToCommaDelimitedString({e})", ("org.springframework.util.StringUtils",)),
}
_LIST_TO_STRING_OK = re.compile(r"\.\s*(?:getContexts|getLabelFilter|getLabels)\s*\(\s*\)$")
_INCOMPATIBLE_RX = re.compile(r"(?:incompatible types|Inkompatible Typen): ([\w.$]+(?:<[\w.$<>, ?]+>)?) "
                              r"(?:cannot be converted to|kann nicht in) ([\w.$]+(?:<[\w.$<>, ?]+>)?)")
_SYMBOL_RX = re.compile(r"(?:symbol|Symbol):\s+(?:method|Methode) (\w+)\(([^)]*)\)")
_LOCATION_RX = re.compile(r"(?:location|Ort):\s+(.*)")
_CTOR_RX = re.compile(r"(?:constructor|Konstruktor) (\w+) in (?:class|Klasse) ([\w.$]+)")
_REQUIRED_RX = re.compile(r"(?:required|Erforderlich):\s+([\w.$]+)\s*$", re.M)
_NO_ARGS_RX = re.compile(r"(?:found|Ermittelt):\s+(?:no arguments|keine Argumente)")


_NEVER_THROWN_RX = re.compile(r"(?:exception|Ausnahme) ([\w.$]+) (?:is never thrown in body of corresponding try statement|"
                              r"wird nie im (?:Body|Hauptteil) der entsprechenden try-Anweisung ausgel)")
_ALREADY_CAUGHT_RX = re.compile(r"(?:exception|Ausnahme) ([\w.$]+) (?:has already been caught|wurde bereits abgefangen)")
_NO_PACKAGE_RX = re.compile(r"(?:package|Package|Paket) ([\w.]+) (?:does not exist|ist nicht vorhanden|existiert nicht)")


def _remove_catch(text: str, i: int, exc: str) -> tuple[str, str] | None:
    """Remove a catch alternative or clause that can never run (javac: never thrown / already caught).
    i points at `catch` (single type) or at the type inside a multi-catch."""
    if text.startswith("catch", i):
        po = text.index("(", i)
        pc = balanced(text, po)
        types = [x.strip() for x in text[po + 1:pc].rsplit(None, 1)[0].split("|")] if pc != -1 else []
        bo = text.find("{", pc)
        bc = balanced(text, bo, "{", "}") if bo != -1 else -1
        if bc == -1 or len(types) != 1:
            return None
        prev_close = text.rfind("}", 0, i)                    # end of the try block or of the previous catch
        after = text[bc + 1:]
        more = re.match(r"\s*(?:catch|finally)\b", after) is not None
        # find the try this clause belongs to
        k, try_at = prev_close, None
        for tm in reversed(list(re.finditer(r"\btry\b", text[:prev_close]))):
            ob = text.find("{", tm.end())
            res = re.match(r"\s*\(", text[tm.end():])
            if res:                                           # try-with-resources
                rc = balanced(text, tm.end() + res.end() - 1)
                ob = text.find("{", rc)
            cb = balanced(text, ob, "{", "}")
            if cb == -1:
                continue
            # walk the try block and its catch clauses up to this one
            pos = cb
            while pos < prev_close:
                cm = re.match(r"\s*catch\s*\(", text[pos + 1:])
                if not cm:
                    break
                cpc = balanced(text, pos + 1 + cm.end() - 1)
                cbo = text.find("{", cpc)
                pos = balanced(text, cbo, "{", "}")
            if pos == prev_close:
                try_at = (tm.start(), ob, cb, bool(res))
                break
        if try_at is None:
            return None
        only = try_at[2] == prev_close and not more
        if only and not try_at[3]:
            # the only clause of a plain try: the try is pointless, keep its body
            body = text[try_at[1] + 1:try_at[2]]
            lines = body.split("\n")
            while lines and not lines[0].strip():
                lines.pop(0)
            while lines and not lines[-1].strip():
                lines.pop()
            ind_try = re.match(r"[ \t]*", text[text.rfind("\n", 0, try_at[0]) + 1:]).group(0)
            ind_body = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
            body = "\n".join(ind_try + l[ind_body:] if l.strip() else "" for l in lines).lstrip()
            return text[:try_at[0]] + body + text[bc + 1:], f"try/catch of {exc} unwrapped (it can never be thrown there)"
        start = prev_close + 1
        return text[:start] + text[bc + 1:], f"catch ({exc}) removed (it can never run)"
    # multi-catch alternative
    m = re.match(r"[\w.$]+", text[i:])
    if not m:
        return None
    e = i + m.end()
    after = re.match(r"\s*\|\s*", text[e:])
    if after:
        return text[:i] + text[e + after.end():], f"{exc} removed from a multi-catch (it can never be thrown there)"
    before = re.search(r"\s*\|\s*$", text[:i])
    if before:
        return text[:before.start()] + text[e:], f"{exc} removed from a multi-catch (it can never be thrown there)"
    return None


class ClassIndex:
    """Simple class name -> fully qualified names, from the jars of the build's classpath (for classes that moved)."""
    def __init__(self, entries: list[str]):
        import zipfile
        self.names: dict[str, set] = {}
        for e in entries:
            if not e.endswith(".jar") or not os.path.exists(e):
                continue
            try:
                with zipfile.ZipFile(e) as z:
                    for n in z.namelist():
                        if n.endswith(".class") and "$" not in n and not n.startswith(("META-INF/", "module-info")):
                            fq = n[:-6].replace("/", ".")
                            self.names.setdefault(fq.rsplit(".", 1)[-1], set()).add(fq)
            except (OSError, zipfile.BadZipFile):
                continue

    def moved(self, old_fqcn: str) -> str | None:
        """The unique new home of a class whose package is gone (closest package wins a tie on prefix length)."""
        simple, old_pkg = old_fqcn.rsplit(".", 1)[-1], old_fqcn.rsplit(".", 1)[0]
        cands = [c for c in self.names.get(simple, ()) if c.rsplit(".", 1)[0] != old_pkg and not c.startswith("javax.")
                 and ".internal." not in c and ".shaded." not in c and ".shade." not in c]
        if not cands:
            return None
        def common(c):
            a, b = c.split("."), old_pkg.split(".")
            n = 0
            while n < min(len(a), len(b)) and a[n] == b[n]:
                n += 1
            return n
        best = max(common(c) for c in cands)
        top = [c for c in cands if common(c) == best]
        return top[0] if len(top) == 1 and best >= 2 else None


def _simple_type(t: str) -> str:
    """java.util.List<java.lang.String> -> List<String>"""
    return re.sub(r"[\w$]+\.", "", t.replace(" ", ""))


def _fix_at(text: str, i: int, msg: str, imports: set, fields: list, ctx: dict | None = None) -> tuple[str, str] | None:
    """One compile error with a mechanical fix: (new text, description) or None."""
    ctx = ctx if ctx is not None else {}
    m = _INCOMPATIBLE_RX.search(msg)
    if m:
        frm, to = _simple_type(m.group(1)), _simple_type(m.group(2))
        conv = _CONVERSIONS.get((frm, to))
        if not conv or m.group(1) == "java.sql.Date":
            return None
        span = _expr_span(text, i)
        if not span:
            return None
        tmpl, types = conv
        e = text[span[0]:span[1]]
        if (frm, to) == ("List<String>", "String") and not _LIST_TO_STRING_OK.search(e):
            return None
        if (frm, to) == ("Timestamp", "LocalDateTime"):
            vm = re.fullmatch(r"(?:java\.sql\.)?Timestamp\s*\.\s*valueOf\s*\((.*)\)", e, re.S)
            if vm and len(split_top_level(vm.group(1))) == 1 and not re.match(r"\s*\"", vm.group(1)):
                return text[:span[0]] + vm.group(1).strip() + text[span[1]:], "Timestamp.valueOf(LocalDateTime) unwrapped (the field is a LocalDateTime now)"
        refs = {f.rsplit(".", 1)[1]: _type_ref(text, f, imports) for f in types}
        return text[:span[0]] + tmpl.format(e=e, **refs) + text[span[1]:], f"{frm} -> {to} converted"
    for rx in (_NEVER_THROWN_RX, _ALREADY_CAUGHT_RX):
        em = rx.search(msg)
        if em:
            return _remove_catch(text, i, em.group(1).rsplit(".", 1)[-1])
    pm = _NO_PACKAGE_RX.search(msg)
    if not pm:
        # the package still exists, the class moved out of it: "cannot find symbol / symbol: class X / location: package P"
        cm_ = re.search(r"(?:symbol|Symbol):\s+(?:class|Klasse) (\w+)", msg)
        lm_ = re.search(r"(?:location|Ort):\s+(?:package|Package|Paket) ([\w.]+)", msg)
        if cm_ and lm_:
            pm = lm_
    if pm:
        ls = text.rfind("\n", 0, i) + 1
        le = text.find("\n", i)
        line = text[ls:le if le != -1 else len(text)]
        im = re.match(r"(\s*import\s+(?:static\s+)?)([\w.]+)(\s*;.*)$", line)
        if not im or not im.group(2).startswith(pm.group(1) + "."):
            return None
        rest = im.group(2)[len(pm.group(1)) + 1:]
        cls = pm.group(1) + "." + rest.split(".")[0]
        if "classindex" not in ctx:
            cp = ctx.get("classpath")
            ctx["classindex"] = ClassIndex(cp() if callable(cp) else (cp or []))
        new_cls = ctx["classindex"].moved(cls)
        if not new_cls:
            return None
        member = rest.split(".", 1)[1] if "." in rest else None
        new_line = im.group(1) + new_cls + ("." + member if member else "") + im.group(3)
        return text[:ls] + new_line + text[ls + len(line):], f"moved class {cls} -> {new_cls}"
    sm, loc = _SYMBOL_RX.search(msg), _LOCATION_RX.search(msg)
    if sm and sm.group(1) == "load" and loc and "PDDocument" in loc.group(1):
        mm = re.match(r"\.\s*load\s*\(", text[i:])
        rm = re.search(r"\bPDDocument\s*$", text[:i])
        if mm and rm:
            po = i + mm.end() - 1
            pc = balanced(text, po)
            args = split_top_level(text[po + 1:pc]) if pc != -1 else []
            first = sm.group(2).split(",")[0].strip().rsplit(".", 1)[-1]
            if not args or first not in ("InputStream", "File", "byte[]"):
                return None
            loader = _type_ref(text, "org.apache.pdfbox.Loader", imports)
            if first == "InputStream":
                buf = _type_ref(text, "org.apache.pdfbox.io.RandomAccessReadBuffer", imports)
                args[0] = f"new {buf}({args[0]})"
            return text[:rm.start()] + f"{loader}.loadPDF(" + ", ".join(args) + ")" + text[pc + 1:], "PDFBox 3: PDDocument.load -> Loader.loadPDF"
    if sm and sm.group(1) in ("getLabels", "setLabels") and loc and "LiquibaseProperties" in loc.group(1):
        mm = re.match(r"\.\s*(?:get|set)Labels\s*\(", text[i:])
        if mm:
            new_name = "getLabelFilter(" if sm.group(1) == "getLabels" else "setLabelFilter("
            return text[:i] + "." + new_name + text[i + mm.end():], "Boot 3 LiquibaseProperties labels -> labelFilter"
    if sm and sm.group(1) == "getTime" and loc and "LocalDateTime" in loc.group(1):
        mm = re.match(r"\.\s*getTime\s*\(\s*\)", text[i:])
        if mm:
            z = _type_ref(text, "java.time.ZoneId", imports)
            return (text[:i] + f".atZone({z}.systemDefault()).toInstant().toEpochMilli()" + text[i + mm.end():],
                    "LocalDateTime.getTime() -> epoch millis")
    if sm and sm.group(1) == "getUnicodeCmap":
        mm = re.match(r"\.\s*getUnicodeCmap\s*\(", text[i:])
        if mm:
            new = text[:i] + ".getUnicodeCmapLookup(" + text[i + mm.end():]
            ls = new.rfind("\n", 0, i) + 1
            line_head = new[ls:i]
            if re.search(r"\bCmapSubtable\s+\w+\s*=", line_head):
                new = new[:ls] + re.sub(r"\bCmapSubtable(\s+\w+\s*=)", r"CmapLookup\1", line_head, 1) + new[i:]
                imports.add("org.apache.fontbox.ttf.CmapLookup")
                new = drop_unused_imports(new, ["org.apache.fontbox.ttf.CmapSubtable"])
            return new, "FontBox 3: getUnicodeCmap -> getUnicodeCmapLookup"
    cm = _CTOR_RX.search(msg)
    if cm and _NO_ARGS_RX.search(msg) and _REQUIRED_RX.search(msg):
        req = _REQUIRED_RX.search(msg).group(1)
        mm = re.match(r"new\s+[\w.]+\s*(?:<[^>]*>)?\s*\(\s*\)", text[i:])
        if not mm:
            return None
        if req.endswith(".PDFStreamEngine") or req == "PDFStreamEngine":
            outer = re.search(r"\bclass\s+(\w+)\s+extends\s+\w+", text)
            if not outer:
                return None
            arg, what = f"{outer.group(1)}.this", "PDFBox 3: OperatorProcessor gets its PDFStreamEngine"
        elif req.rsplit(".", 1)[-1] == "EntityManager" and re.search(r"@(?:Configuration|Component|Service|Repository)\b", text):
            fm = re.search(r"\bEntityManager\s+(\w+)\s*[;=]", text)
            if fm:
                arg = fm.group(1)
            else:
                arg = "entityManager"
                if not fields:
                    fields.append(req)
            what = f"{cm.group(1)} gets the shared EntityManager (@PersistenceContext)"
        else:
            return None
        close = i + mm.end() - 1
        return text[:close] + arg + text[close:], what
    return None


def _add_field(text: str, fqcn: str) -> str:
    """@PersistenceContext EntityManager field at the top of the first class body."""
    cm = re.search(r"\bclass\s+\w+[^{]*\{[ \t]*\n", text)
    if not cm:
        return text
    nxt = re.search(r"\n([ \t]+)\S", text[cm.end() - 1:])
    ind = nxt.group(1) if nxt else "    "
    pkg = fqcn.rsplit(".", 1)[0]
    blank_next = re.match(r"[ \t]*\n", text[cm.end():]) is not None
    field = f"{ind}@PersistenceContext\n{ind}private EntityManager entityManager;\n" + ("" if blank_next else "\n")
    text = text[:cm.end()] + field + text[cm.end():]
    return add_import(add_import(text, f"{pkg}.PersistenceContext"), fqcn)


def autofix_compile_errors(root: Path, log: Path, classpath=None) -> list[str]:
    """Fix compile errors that have exactly one safe fix:
    - a pattern-switch arm 'dominated by a preceding case label' can never match (OpenRewrite's if/else-instanceof ->
      switch conversion produces these when a later type is a subtype of an earlier one): remove it;
    - type changes of the new APIs (Spring Batch 5 LocalDateTime, Spring 6 HttpStatusCode, FontBox 3 CmapLookup),
      PDFBox 3 OperatorProcessor(PDFStreamEngine) and constructors that now need the EntityManager."""
    changes = []
    text_log = read(log) or ""
    hits: dict[str, set] = {}
    for m in _DOMINATED_RX.finditer(text_log):
        hits.setdefault(m.group(1), set()).add(int(m.group(2)))
    for f, line_nos in hits.items():
        p = Path(f)
        if not p.exists() or is_generated(p, root):
            continue
        t = read(p) or ""
        new = t
        for ln in sorted(line_nos, reverse=True):      # bottom-up keeps the other line numbers valid
            r = _remove_switch_arm(new, ln)
            if r is not None:
                new = r
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root) if str(p).startswith(str(root)) else p}: removed {len(line_nos)} unreachable switch arm(s) "
                           f"(dominated by a preceding case)")
    ctx = {"classpath": classpath}
    by_file: dict[str, list] = {}
    for f, ln, col, msg in compile_errors(text_log):
        by_file.setdefault(f, []).append((ln, col, msg))
    for f, errs in by_file.items():
        p = Path(f)
        if not p.exists() or f in hits or is_generated(p, root):
            continue
        t = read(p) or ""
        new, imports, fields, what = t, set(), [], []
        for ln, col, msg in sorted(errs, key=lambda x: (x[0], x[1]), reverse=True):   # bottom-up, right-to-left
            i = _offset(new, ln, col)
            r = _fix_at(new, i, msg, imports, fields, ctx) if i is not None else None
            if r:
                new = r[0]
                what.append(r[1])
        for fq in fields:
            new = _add_field(new, fq)
        for imp in sorted(imports):
            new = add_import(new, imp)
        # imports only the replaced code used (Timestamp after unwrapping Timestamp.valueOf, ...)
        new = drop_unused_imports(new, [i for i in java_imports(t) if not i.endswith("*") and uses_simple_name(t, i.rsplit(".", 1)[-1])
                                        and i in java_imports(new)])
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root) if str(p).startswith(str(root)) else p}: {'; '.join(sorted(set(what)))}")
    return changes


def fix_annotation_processors(root: Path, boot_version: str | None, local_repo: Path) -> tuple[list[str], list[str]]:
    """Annotation processors run inside javac; one still built for javax crashes the compiler
    ("Fatal error compiling: NoClassDefFoundError: javax/persistence/Entity"). Boot's management does not reach
    <annotationProcessorPaths> or plugin dependencies (maven-processor-plugin), so fix them there:
    Hibernate's metamodel generator (org.hibernate -> org.hibernate.orm; hibernate-processor on Boot 4),
    javax.persistence-api -> jakarta.persistence-api, Querydsl apt -> 5.x with the jakarta classifier."""
    changes, todo = [], []
    managed = boot_managed_versions(boot_version, local_repo) if boot_version else {}
    if not managed:
        return [], []
    proc = ("org.hibernate.orm", "hibernate-processor") if ("org.hibernate.orm", "hibernate-processor") in managed \
        else ("org.hibernate.orm", "hibernate-jpamodelgen")
    proc_v = managed.get(proc) or managed.get(("org.hibernate.orm", "hibernate-core"))
    jpa_v = managed.get(("jakarta.persistence", "jakarta.persistence-api"))
    mapping = {
        ("org.hibernate", "hibernate-jpamodelgen"): (proc, proc_v),
        ("org.hibernate.orm", "hibernate-jpamodelgen"): (proc, proc_v),
        ("javax.persistence", "javax.persistence-api"): (("jakarta.persistence", "jakarta.persistence-api"), jpa_v),
        ("javax.persistence", "persistence-api"): (("jakarta.persistence", "jakarta.persistence-api"), jpa_v),
        ("org.hibernate.javax.persistence", "hibernate-jpa-2.1-api"): (("jakarta.persistence", "jakarta.persistence-api"), jpa_v),
        ("jakarta.persistence", "jakarta.persistence-api"): (("jakarta.persistence", "jakarta.persistence-api"), jpa_v),
    }
    for bf in build_files(root):
        if bf.name != "pom.xml":
            continue
        t = read(bf) or ""
        plugin_spans = [m.span() for m in re.finditer(r"<plugin>.*?</plugin>", t, re.S)]
        def fix(m):
            blk = m.group(0)
            in_plugin = any(a <= m.start() < z for a, z in plugin_spans)
            g, a, v = _first_tag(blk, "groupId"), _first_tag(blk, "artifactId"), _first_tag(blk.split("<exclusions>")[0], "version")
            target = mapping.get((g, a))
            if target and target[1]:
                (ng, na), nv = target
                # outside plugins Boot manages the version; inside <path>/plugin deps it must be explicit
                needs_version = in_plugin or m.group(1) == "path"
                if (ng, na) == (g, a) and (not v or v.startswith("${") or vtuple(v)[:2] >= vtuple(nv)[:2]):
                    return blk
                out = blk.replace(f"<groupId>{g}</groupId>", f"<groupId>{ng}</groupId>", 1).replace(f"<artifactId>{a}</artifactId>", f"<artifactId>{na}</artifactId>", 1)
                if v:
                    out = out.replace(f"<version>{v}</version>", f"<version>{nv}</version>" if needs_version else "", 1)
                elif needs_version:
                    out = out.replace(f"<artifactId>{na}</artifactId>", f"<artifactId>{na}</artifactId><version>{nv}</version>", 1)
                return out
            if g == "com.querydsl" and a in ("querydsl-apt", "querydsl-jpa") and v and not v.startswith("${") and vtuple(v)[0] < 5:
                return blk.replace(f"<version>{v}</version>", "<version>5.1.0</version>", 1)
            return blk
        new = re.sub(r"<(dependency|path)>(?:(?!<\1>).)*?</\1>", fix, t, flags=re.S)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: annotation processors -> Jakarta versions ({proc[1]} {proc_v}, jakarta.persistence-api {jpa_v})")
    return changes, todo


def fix_jaxws_target(root: Path) -> list[str]:
    """wsimport's `target` is the JAX-WS/JAXB spec version of the generated code: 2.x is javax-era, 4.x tooling needs 3.0."""
    changes = []
    for bf in build_files(root):
        if bf.name != "pom.xml":
            continue
        t = read(bf) or ""
        def fix(m):
            blk = m.group(0)
            body = re.sub(r"<(dependencies|executions|configuration)>.*?</\1>", "", blk, flags=re.S)
            v = _first_tag(body, "version")
            if not v or v.startswith("${") or vtuple(v)[0] < 4:
                return blk
            blk = re.sub(r"(<target>)2\.\d(</target>)", r"\g<1>3.0\g<2>", blk)
            blk = re.sub(r"(<(?:arg|argument)>\s*-target\s+)2\.\d", r"\g<1>3.0", blk)
            blk = re.sub(r"(<(?:arg|argument)>-target</(?:arg|argument)>\s*<(?:arg|argument)>)2\.\d", r"\g<1>3.0", blk)
            return blk
        new = re.sub(r"<plugin>(?:(?!<plugin>).)*?<artifactId>jaxws-maven-plugin</artifactId>.*?</plugin>", fix, t, flags=re.S)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: jaxws-maven-plugin target 2.x -> 3.0 (Jakarta XML Web Services / Binding)")
    return changes


HTTPTRACE_JAVA = [
    ("org.springframework.boot.actuate.trace.http.InMemoryHttpTraceRepository", "org.springframework.boot.actuate.web.exchanges.InMemoryHttpExchangeRepository"),
    ("org.springframework.boot.actuate.trace.http.HttpTraceRepository", "org.springframework.boot.actuate.web.exchanges.HttpExchangeRepository"),
    ("org.springframework.boot.actuate.trace.http.HttpTrace", "org.springframework.boot.actuate.web.exchanges.HttpExchange"),
    ("org.springframework.boot.actuate.trace.http.Include", "org.springframework.boot.actuate.web.exchanges.Include"),
]


def fix_httptrace(root: Path) -> list[str]:
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if "HttpTrace" not in t and "actuate.trace.http" not in t:
            continue
        new = t
        for a, b in HTTPTRACE_JAVA:
            new = new.replace(a, b)
        for a, b in (("InMemoryHttpTraceRepository", "InMemoryHttpExchangeRepository"), ("HttpTraceRepository", "HttpExchangeRepository"),
                     ("HttpTrace", "HttpExchange")):
            new = re.sub(r"\b" + a + r"\b", b, new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: HttpTrace* -> HttpExchange* (actuator httpexchanges)")
    for f in config_files(root):
        c = ConfigFile(f)
        hit = False
        for e in c.keys_matching(r"management\.trace\.http\.|management\.endpoint\.httptrace\.|management\.endpoints\.web\.exposure\.(include|exclude)$"):
            k, v = e["key"], e["value"]
            nk = k.replace("management.trace.http.", "management.httpexchanges.recording.").replace("management.endpoint.httptrace.", "management.endpoint.httpexchanges.")
            nv = re.sub(r"\bhttptrace\b", "httpexchanges", v) if "exposure" in k else v
            if (nk, nv) != (k, v):
                doc = c.remove(k); hit = True
                c.put(nk, nv, doc=doc or 0)
        if hit and c.save():
            changes.append(f"{rel(f, root)}: httptrace settings -> httpexchanges")
    return changes


TRAILING_SLASH_SERVLET = """package {pkg};

import org.springframework.boot.web.servlet.FilterRegistrationBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.Ordered;
import org.springframework.web.filter.UrlHandlerFilter;

/**
 * Added by spring-migrate. Spring Framework 6 no longer matches "/orders/" to {{@code @GetMapping("/orders")}}.
 * This filter strips a trailing slash before Spring Security and Spring MVC see the request, so existing clients keep
 * working and security rules are evaluated against the same path the controller is mapped to.
 * Delete this class once no client relies on trailing slashes.
 */
@Configuration(proxyBeanMethods = false)
public class TrailingSlashCompatibilityConfig {{
    @Bean
    public FilterRegistrationBean<UrlHandlerFilter> trailingSlashCompatibilityFilter() {{
        FilterRegistrationBean<UrlHandlerFilter> registration =
                new FilterRegistrationBean<>(UrlHandlerFilter.trailingSlashHandler("/**").wrapRequest().build());
        registration.setOrder(Ordered.HIGHEST_PRECEDENCE);
        return registration;
    }}
}}
"""

TRAILING_SLASH_REACTIVE = """package {pkg};

import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.web.filter.reactive.UrlHandlerFilter;

/**
 * Added by spring-migrate. Spring Framework 6 no longer matches "/orders/" to {{@code @GetMapping("/orders")}}.
 * This filter strips a trailing slash before Spring Security and WebFlux see the request.
 * Delete this class once no client relies on trailing slashes.
 */
@Configuration(proxyBeanMethods = false)
public class TrailingSlashCompatibilityConfig {{
    @Bean
    @Order(Ordered.HIGHEST_PRECEDENCE)
    public UrlHandlerFilter trailingSlashCompatibilityFilter() {{
        return UrlHandlerFilter.trailingSlashHandler("/**").mutateRequest().build();
    }}
}}
"""


def fix_trailing_slash(root: Path) -> list[str]:
    """One filter per Spring Boot application (multi-module builds can have several apps)."""
    changes = []
    for app in java_sources(root, main_only=True):
        t = read(app) or ""
        if "@SpringBootApplication" not in t:
            continue
        mod = module_of(app, root)
        bf = module_build_file(mod)
        builds = reactor_text(root, bf) if bf else ""
        servlet = re.search(r"spring-boot-starter-web(?![\w-])|spring-boot-starter-webmvc", builds)
        reactive = "spring-boot-starter-webflux" in builds and not servlet
        mod_src = " ".join(read(p) or "" for p in java_sources(mod))
        if not (servlet or reactive) or re.search(r"setUseTrailingSlashMatch\s*\(\s*true|UrlHandlerFilter", mod_src):
            continue
        pm = re.search(r"^\s*package\s+([\w.]+)\s*;", t, re.M)
        if not pm:
            continue
        target = app.parent / "TrailingSlashCompatibilityConfig.java"
        if target.exists():
            continue
        write_file(target, (TRAILING_SLASH_SERVLET if servlet else TRAILING_SLASH_REACTIVE).format(pkg=pm.group(1)))
        changes.append(f"{rel(target, root)}: keeps Spring 5 trailing-slash matching (UrlHandlerFilter, runs before Spring Security)")
    return changes


DIALECT_MAP = [
    (r"PostgreSQL(?:8[12]|9[0-5]?|10)Dialect", "PostgreSQLDialect"), (r"PostgresPlus\w*Dialect", "PostgresPlusDialect"),
    (r"MySQL(?:5|55|57|8)?(?:InnoDB|MyISAM)?Dialect", "MySQLDialect"), (r"MariaDB(?:10[0-9]*|53)?Dialect", "MariaDBDialect"),
    (r"Oracle(?:8i|9i|10g|12c)Dialect", "OracleDialect"), (r"SQLServer(?:2005|2008|2012|2016)Dialect", "SQLServerDialect"),
    (r"(?:H2|HSQL|Derby\w*)Dialect", None),
]


DB2_PLATFORM_DIALECT = {"luw": "DB2Dialect", "zos": "DB2zDialect", "ibmi": "DB2iDialect"}
# Hibernate 6/7 core still has these DB2 dialects; every other DB2 dialect (DB2390Dialect, DB2400Dialect, DB297Dialect, ...)
# is gone in Hibernate 7 (DB2400* only deprecated in 6.6).
_DB2_RX = r"DB2(?:390|400|z|i)?(?:V\d+R?\d*|\d+)?Dialect"


def db2_dialect(name: str, platform: str | None) -> str:
    """Hibernate 6 DB2 dialect for a Hibernate 5 one. Without an explicit platform each dialect keeps its platform
    (DB2390* = z/OS, DB2400* = IBM i); with one (e.g. the database moved from z/OS to LUW) all of them go there."""
    if platform:
        return DB2_PLATFORM_DIALECT[platform]
    if re.match(r"DB2(?:390|z)", name):
        return "DB2zDialect"
    if re.match(r"DB2(?:400|i)", name):
        return "DB2iDialect"
    return "DB2Dialect"


def h6_dialect(name: str, platform: str | None) -> str | None:
    """Hibernate 6 replacement for a (simple) Hibernate dialect class name, None when it stays."""
    if re.fullmatch(_DB2_RX, name):
        new = db2_dialect(name, platform)
        return new if new != name else None
    for rx, generic in DIALECT_MAP:
        if generic and re.fullmatch(rx, name) and generic != name:
            return generic
    return None


# Hibernate 5 type names (StandardBasicTypes.X.getName() / "x") -> the JDBC type whose descriptor gives that Java type
_BASIC_TO_JDBC = {
    "LONG": "BIGINT", "STRING": "VARCHAR", "INTEGER": "INTEGER", "SHORT": "SMALLINT", "BYTE": "TINYINT",
    "BIG_DECIMAL": "NUMERIC", "BIG_INTEGER": "NUMERIC", "DOUBLE": "DOUBLE", "FLOAT": "FLOAT", "BOOLEAN": "BOOLEAN",
    "DATE": "DATE", "TIME": "TIME", "TIMESTAMP": "TIMESTAMP", "CHARACTER": "CHAR", "BINARY": "VARBINARY",
    "TEXT": "LONGVARCHAR", "CLOB": "CLOB", "BLOB": "BLOB", "MATERIALIZED_CLOB": "CLOB", "MATERIALIZED_BLOB": "BLOB",
}
_SEQUENCE_BASES = re.compile(r"DB2|Oracle|PostgreSQL|PostgresPlus|H2|HSQL|SQLServer|MariaDB|Derby|CockroachDB|HANA|Informix|Ingres")
_REGISTER_TYPE_RX = re.compile(
    r"(?P<comments>(?:^[ \t]*//[^\n]*\n)*)^[ \t]*(?:this\.)?registerHibernateType\(\s*(?:java\.sql\.)?Types\.(?P<code>\w+)\s*,"
    r"\s*(?:(?P<len>\d+)L?\s*,\s*)?(?:(?:org\.hibernate\.type\.)?StandardBasicTypes\.(?P<basic>\w+)\.getName\(\)|\"(?P<name>\w+)\")"
    r"\s*\)\s*;[ \t]*\r?\n", re.M)
_SUPPORTS_SEQ_RX = re.compile(r"(?:^[ \t]*@Override\s*\n)?^([ \t]*)public\s+boolean\s+supportsSequences\s*\(\s*\)\s*\{\s*return\s+(true|false)\s*;\s*\}[ \t]*\r?\n", re.M)
_REMOVED_DIALECT_API = ("registerColumnType", "registerFunction", "supportsPooledSequences", "getSequenceNextValString",
                        "getQuerySequencesString", "getCreateSequenceString", "getLimitString", "supportsLimit",
                        "getIdentityColumnString", "registerHibernateType")


def _class_end(text: str) -> int:
    return text.rstrip().rfind("}")


# ---- JPQL: string literals compared with date/time attributes (Hibernate 6: "Cannot compare left expression of type
# 'java.time.LocalDate' with right expression of type 'java.lang.String'") -> JDBC escape literals {d '...'} / {ts '...'}
_TEMPORAL_KIND = {"LocalDate": "d", "LocalDateTime": "ts", "Instant": "ts", "OffsetDateTime": "ts", "ZonedDateTime": "ts",
                  "Timestamp": "ts", "LocalTime": "t", "Time": "t", "Date": "?", "Calendar": "ts"}
_COLLECTION_RX = re.compile(r"^(?:java\.util\.)?(?:List|Set|Collection|SortedSet|Iterable)<\s*([\w.]+)\s*>$")


class EntityModel:
    """Fields of the project's classes (entities, embeddables, mapped superclasses) from the sources."""
    def __init__(self, root: Path):
        self.fields: dict[str, dict] = {}      # class simple name -> {field: (type, temporal annotation or None)}
        self.parent: dict[str, str] = {}
        self.entity: dict[str, str] = {}       # entity name -> class simple name
        self.ids: dict[str, str | None] = {}   # class simple name -> its @Id attribute (None: composite / @EmbeddedId)
        for p in java_sources(root, main_only=True):
            t = read(p) or ""
            if not re.search(r"@(?:[\w.]+\.)?(?:Entity|Embeddable|MappedSuperclass)\b", t):
                continue
            body = re.sub(r"//[^\n]*|/\*.*?\*/", "", t, flags=re.S)
            fields: dict | None = None
            ids: list = []
            for cm in re.finditer(r"((?:@[\w.]+(?:\s*\([^)]*\))?\s*)*)(?:public\s+|abstract\s+|final\s+)*class\s+(\w+)(?:<[^>]*>)?"
                                  r"(?:\s+extends\s+([\w.]+))?", body):
                name = cm.group(2)
                en = re.search(r"@(?:[\w.]+\.)?Entity\s*\(\s*(?:name\s*=\s*)?\"(\w+)\"", cm.group(1))
                if re.search(r"@(?:[\w.]+\.)?Entity\b", cm.group(1)):
                    self.entity[en.group(1) if en else name] = name
                if cm.group(3):
                    self.parent[name] = cm.group(3).rsplit(".", 1)[-1]
                if fields is None:                   # every class of the file takes all its fields: found once per file,
                    fields = {}                      # not once per class (a file of 400 classes took 400 scans)
                    for fm in re.finditer(r"((?:@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*)*)(?:private|protected|public)\s+(?!static\b)"
                                          r"(?:final\s+|transient\s+)*([\w.]+(?:\s*<[\w.<>, ?]+>)?(?:\[\])?)\s+(\w+)\s*[;=]", body):
                        temporal = re.search(r"@Temporal\s*\(\s*(?:TemporalType\.)?(\w+)", fm.group(1))
                        fields[fm.group(3)] = (fm.group(2).replace(" ", ""), temporal.group(1) if temporal else None)
                        if re.search(r"@(?:[\w.]+\.)?EmbeddedId\b", fm.group(1)):
                            ids.append(None)
                        elif re.search(r"@(?:[\w.]+\.)?Id\b", fm.group(1)):
                            ids.append(fm.group(3))
                # the classes of a file share one dict (only read later); a name declared in two files gets both
                self.fields[name] = {**self.fields[name], **fields} if name in self.fields else fields
                if ids:                              # a second @Id or an @EmbeddedId: composite
                    self.ids[name] = ids[0] if len(ids) == 1 and ids[0] is not None and name not in self.ids else None

    def field(self, cls: str, name: str):
        seen = set()
        while cls and cls not in seen:
            seen.add(cls)
            if name in self.fields.get(cls, {}):
                return self.fields[cls][name]
            cls = self.parent.get(cls)
        return None

    def id_of(self, cls: str) -> str | None:
        """The simple @Id attribute of a class or its superclasses (None: unknown or composite)."""
        seen = set()
        while cls and cls not in seen:
            seen.add(cls)
            if cls in self.ids:
                return self.ids[cls]
            cls = self.parent.get(cls)
        return None

    def path_type(self, aliases: dict, path: str):
        """(type, temporal) of alias.a.b, following embeddables, to-one and collection associations."""
        parts = path.split(".")
        cls = aliases.get(parts[0])
        if not cls or len(parts) < 2:
            return None
        ft = None
        for i, part in enumerate(parts[1:]):
            ft = self.field(cls, part)
            if not ft:
                return None
            t = ft[0]
            cm = _COLLECTION_RX.match(t)
            cls = (cm.group(1) if cm else t).rsplit(".", 1)[-1]
        return ft


def _jpql_aliases(query: str, model: EntityModel) -> dict:
    aliases = {}
    for m in re.finditer(r"\bfrom\s+([\w.]+)\s+(?:as\s+)?(\w+)", query, re.I):
        ent = m.group(1).rsplit(".", 1)[-1]
        cls = model.entity.get(ent) or (ent if ent in model.fields else None)
        if cls and m.group(2).lower() not in ("where", "join", "left", "inner", "order", "group"):
            aliases[m.group(2)] = cls
    # joins may refer to aliases declared before them: resolve in order, twice for forward references
    for _ in range(2):
        for m in re.finditer(r"\bjoin\s+(?:fetch\s+)?(\w+(?:\.\w+)+)\s+(?:as\s+)?(\w+)", query, re.I):
            ft = model.path_type(aliases, m.group(1))
            if ft:
                cm = _COLLECTION_RX.match(ft[0])
                aliases[m.group(2)] = (cm.group(1) if cm else ft[0]).rsplit(".", 1)[-1]
    return aliases


_DATE_LIT = r"'(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?)?|\d{2}:\d{2}(?::\d{2})?)'"
_QUERY_START_RX = re.compile(r"@(?:Query|NamedQuery|NamedNativeQuery)\s*\(|\.create(?:Native)?Query\s*\(")


def _typed_literal(kind: str, lit: str) -> str | None:
    if kind == "d":
        return f"{{d '{lit[:10]}'}}" if re.match(r"\d{4}-\d{2}-\d{2}$", lit) else None
    if kind == "ts":
        if re.match(r"\d{4}-\d{2}-\d{2}$", lit):
            lit += " 00:00:00"
        lit = lit.replace("T", " ")
        if re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", lit):
            lit += ":00"
        return f"{{ts '{lit}'}}" if re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", lit) else None
    if kind == "t":
        return f"{{t '{lit if lit.count(':') == 2 else lit + ':00'}'}}" if re.match(r"\d{2}:\d{2}", lit) else None
    return None


def fix_jpql_temporal_literals(root: Path) -> list[str]:
    model = None
    changes = []
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(_DATE_LIT, t) or not _QUERY_START_RX.search(t):
            continue
        model = model or EntityModel(root)
        new, pos, n = t, 0, 0
        while True:
            qm = _QUERY_START_RX.search(new, pos)
            if not qm:
                break
            e = balanced(new, qm.end() - 1)
            if e == -1:
                break
            span = new[qm.end():e]
            pos = e
            if "Native" in qm.group(0) or re.search(r"nativeQuery\s*=\s*true", span) or not re.search(_DATE_LIT, span):
                continue
            # the query as JPQL text: the string literals and text blocks of the annotation/call joined
            query = " ".join(re.findall(r'"""(.*?)"""|"((?:\\.|[^"\\])*)"', span, re.S) and
                             [a or b for a, b in re.findall(r'"""(.*?)"""|"((?:\\.|[^"\\])*)"', span, re.S)])
            aliases = _jpql_aliases(query, model)
            if not aliases:
                continue
            def kind_of(path):
                ft = model.path_type(aliases, path)
                if not ft:
                    return None
                simple = ft[0].rsplit(".", 1)[-1]
                k = _TEMPORAL_KIND.get(simple)
                if k == "?":                       # java.util.Date: @Temporal decides (default TIMESTAMP)
                    k = {"DATE": "d", "TIME": "t"}.get(ft[1] or "", "ts")
                return k
            def sub_cmp(m):
                k = kind_of(m.group(1))
                lit = _typed_literal(k, m.group(3)) if k else None
                return f"{m.group(1)} {m.group(2)} {lit}" if lit else m.group(0)
            def sub_cmp_rev(m):
                k = kind_of(m.group(3))
                lit = _typed_literal(k, m.group(1)) if k else None
                return f"{lit} {m.group(2)} {m.group(3)}" if lit else m.group(0)
            def sub_between(m):
                k = kind_of(m.group(1))
                a_, b_ = (_typed_literal(k, m.group(3)), _typed_literal(k, m.group(4))) if k else (None, None)
                return f"{m.group(1)} {m.group(2)} {a_} and {b_}" if a_ and b_ else m.group(0)
            ns = re.sub(rf"\b([A-Za-z_]\w*(?:\.\w+)+)\s*(=|<>|!=|<=|>=|<|>)\s*{_DATE_LIT}", sub_cmp, span)
            ns = re.sub(rf"{_DATE_LIT}\s*(=|<>|!=|<=|>=|<|>)\s*([A-Za-z_]\w*(?:\.\w+)+)\b", sub_cmp_rev, ns)
            ns = re.sub(rf"\b([A-Za-z_]\w*(?:\.\w+)+)\s+((?:not\s+)?between)\s+{_DATE_LIT}\s+and\s+{_DATE_LIT}", sub_between, ns, flags=re.I)
            if ns != span:
                n += 1
                new = new[:qm.end()] + ns + new[e:]
                pos = qm.end() + len(ns)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: date/time string literals in {n} JPQL quer{'y' if n == 1 else 'ies'} -> typed literals "
                           f"({{d '...'}}/{{ts '...'}}; Hibernate 6 does not compare them with strings)")
    return changes


# ---- native query values and DISTINCT ordering: OpenJPA vs Hibernate ----------------------------------------------------
# Verified with OpenJPA 3.2 and Hibernate 5.6/6.6/7.4 on the same table. OpenJPA hands out what the JDBC driver returns
# (getObject: SMALLINT -> Integer, CHAR(1) -> String, BIGINT -> Long), Hibernate its own mapping (SMALLINT -> Short,
# CHAR(1) -> Character, BIGINT -> BigInteger on 5.6); Hibernate 7 also returns java.time types for DATE/TIME/TIMESTAMP.
_NATIVE_QUERY_RX = re.compile(r"\.\s*createNativeQuery\s*\(|\bnativeQuery\s*=\s*true\b|@NamedNativeQuery\b")
_NATIVE_DATETIME_KEY = "hibernate.query.native.prefer_jdbc_datetime_types"
_ARGS = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
_CAST_TO = r"\(\s*(String|Integer|Long|int|long|java\.lang\.(?:String|Integer|Long))\s*\)\s*"
_ARRAY_CAST_RX = re.compile(_CAST_TO + r"(([A-Za-z_$][\w$]*)\s*\[[^\[\]\n;()]+\])(?!\s*[.\[(\w])")
_SINGLE_CAST_RX = re.compile(_CAST_TO + rf"([A-Za-z_$][\w$]*(?:\s*{_ARGS})?(?:\s*\.\s*[A-Za-z_$][\w$]*(?:\s*{_ARGS})?)*)(?!\s*[.\[(\w])")
_NATIVE_REPO_METHOD_RX = re.compile(rf"@Query\s*{_ARGS}\s*(?:@[\w.]+(?:\s*{_ARGS})?\s*)*(?:public\s+|default\s+)?"
                                    r"([\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*)\s+(\w+)\s*\(")


def fix_native_datetime_types(root: Path) -> tuple[list[str], list[str]]:
    """Hibernate 7 returns LocalDate/LocalTime/LocalDateTime for DATE/TIME/TIMESTAMP columns of native queries - OpenJPA
    and Hibernate 5/6 returned java.sql.Date/Time/Timestamp, so (Timestamp) row[2] or (Date) ... fail with a
    ClassCastException. Hibernate's own setting keeps the JDBC types (verified on 7.4: Timestamp, Date, Time again)."""
    changes, todo = [], []
    state = read_state(root)
    if state.get("native_datetime_types") or not _persistence_module(root) \
            or not any(_NATIVE_QUERY_RX.search(java_code_mask(read(p) or "")) for p in java_sources(root)):
        return changes, todo
    if any(re.search(r"prefer[._]jdbc[._]datetime[._]types", read(p) or "", re.I) for p in walk(root)
           if p.suffix in (".properties", ".yml", ".yaml", ".xml", ".java", ".kt")):
        return changes, todo                        # the project decides itself
    block = ("# spring-migrate: native queries return java.sql.Date/Time/Timestamp for date and time columns, as with Hibernate 6\n"
             "# and OpenJPA - Hibernate 7 returns LocalDate/LocalTime/LocalDateTime there (casts to Timestamp/Date fail)\n"
             f"{_NATIVE_DATETIME_KEY}=true\n")
    hp = _hibernate_properties_file(root)
    tests = [f for f in walk(root) if f.name == "hibernate.properties" and f.parent.as_posix().endswith("/src/test/resources")]
    for f in [hp] + tests:                          # a test hibernate.properties hides the main one in the tests
        t = read(f) or ""
        f.parent.mkdir(parents=True, exist_ok=True)
        write_file(f,(t.rstrip("\n") + "\n\n" if t.strip() else "") + block)
        changes.append(f"{rel(f, root)}: {_NATIVE_DATETIME_KEY}=true - native queries keep returning java.sql date/time types "
                       f"(Hibernate 7 returns java.time types)")
    write_state(root, native_datetime_types=True)
    return changes, todo


def _native_repository_methods(root: Path) -> set[str]:
    """Names of repository methods whose @Query is native and that return raw values (Object, Object[], List<Object[]>...)."""
    out = set()
    for p in java_sources(root):
        t = read(p) or ""
        if "nativeQuery" not in t:
            continue
        mask = java_code_mask(t)
        for m in _NATIVE_REPO_METHOD_RX.finditer(mask):
            if re.search(r"\bnativeQuery\s*=\s*true\b", mask[m.start():m.start(1)]) and re.search(r"\bObject\b", m.group(1)):
                out.add(m.group(2))
    return out


def _rewrite_native_casts(t: str, native_methods: set[str]) -> tuple[str, int]:
    """Casts of values a native query returned: (String)/(Integer)/(Long)/(int)/(long) of an Object[] element, or of
    getSingleResult() of a native query. Rewritten so they accept what Hibernate returns there as well (Character for
    CHAR(1), Short for SMALLINT, BigInteger for BIGINT on 5.6) - the values OpenJPA returned convert to themselves."""
    mask = java_code_mask(t)
    if not (re.search(r"\.\s*createNativeQuery\s*\(", mask)
            or native_methods and re.search(r"\.\s*(?:" + "|".join(map(re.escape, sorted(native_methods))) + r")\s*\(", mask)):
        return t, 0
    typed_arrays = {n for ty, n in re.findall(r"\b([\w.]+)(?:<[^<>;]*>)?\s*\[\s*\]\s+(\w+)\b", mask) if ty != "Object"}
    native_vars = set(re.findall(r"\b(\w+)\s*=\s*[^;]*?\.\s*createNativeQuery\s*\(", mask))
    edits = []
    for m in _ARRAY_CAST_RX.finditer(mask):
        if m.group(3) not in typed_arrays:
            edits.append((m.start(), m.end(), m.group(1).rsplit(".", 1)[-1], t[m.start(2):m.end(2)], True))
    for m in _SINGLE_CAST_RX.finditer(mask):
        chain = m.group(2)
        if re.search(r"\.\s*getSingleResult\s*\(\s*\)$", chain) and ("createNativeQuery" in chain or chain.split(".")[0].strip() in native_vars):
            edits.append((m.start(), m.end(), m.group(1).rsplit(".", 1)[-1], t[m.start(2):m.end(2)], False))
    new, n = t, 0
    for start, end, typ, x, simple in sorted(edits, reverse=True):
        if typ == "String":
            rep = f"Objects.toString({x}, null)"
        elif typ in ("int", "long"):
            rep = f"((Number) {x}).{typ}Value()"
        elif simple:
            rep = f"({x} == null ? null : ((Number) {x}).{typ.lower().replace('integer', 'int')}Value())"
        else:
            rep = f"Optional.ofNullable({x}).map(Number.class::cast).map(Number::{typ.lower().replace('integer', 'int')}Value).orElse(null)"
        new = new[:start] + rep + new[end:]
        n += 1
    if n:
        if "Objects.toString(" in new and "Objects.toString(" not in t:
            new = add_import(new, "java.util.Objects")
        if "Optional.ofNullable(" in new and "Optional.ofNullable(" not in t:
            new = add_import(new, "java.util.Optional")
    return new, n


def fix_native_result_casts(root: Path) -> tuple[list[str], list[str]]:
    """OpenJPA returned the JDBC driver's types from native queries (SMALLINT -> Integer, CHAR(1) -> String), Hibernate
    returns Short and Character there (and BigInteger for BIGINT on 5.6): (Integer) row[0] / (String) row[3] that worked
    on OpenJPA throw a ClassCastException. The casts are rewritten to conversions that give the same values for both
    (verified on OpenJPA 3.2 and Hibernate 5.6/6.6/7.4)."""
    changes = []
    methods = _native_repository_methods(root)
    for p in java_sources(root):
        t = read(p) or ""
        new, n = _rewrite_native_casts(t, methods)
        if n and write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: {n} cast(s) of native query values -> conversions (Hibernate returns SMALLINT as "
                           f"Short and CHAR(1) as Character, OpenJPA returned Integer and String)")
    return changes, []


def _top_level_split(s: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in s:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [x.strip() for x in out + [cur] if x.strip()]


def _query_argument_literals(span: str) -> list[tuple[int, int, str]]:
    """(start, end, text) of the string literals / text blocks that make up the query of @Query(...), @NamedQuery(...)
    or createQuery(...) - the first argument, or the value / query attribute (not countQuery, name, ...)."""
    args, depth, i, start = [], 0, 0, 0
    while i < len(span):
        c = span[i]
        if c == '"':
            j = span.find('"""', i + 3) + 3 if span.startswith('"""', i) else skip_java_literal(span, i)
            i = j if j > i else len(span)
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            args.append((start, i))
            start = i + 1
        i += 1
    args.append((start, len(span)))
    pick = next((a for a in args if re.match(r"\s*(?:value|query)\s*=", span[a[0]:a[1]])), None) \
        or next((a for a in args if not re.match(r"\s*\w+\s*=", span[a[0]:a[1]])), None)
    if not pick:
        return []
    out = []
    for m in re.finditer(r'"""(.*?)"""|"((?:\\.|[^"\\])*)"', span[pick[0]:pick[1]], re.S):
        g = 1 if m.group(1) is not None else 2
        out.append((pick[0] + m.start(g), pick[0] + m.end(g), m.group(g)))
    return out


def _item_spans(s: str, base: int) -> list[tuple[int, int]]:
    """(start, end) of the top-level comma-separated items of s, whitespace trimmed, offset by base."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(s + ","):
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            a, b = start, i
            while a < b and s[a].isspace():
                a += 1
            while b > a and s[b - 1].isspace():
                b -= 1
            if b > a:
                out.append((base + a, base + b))
            start = i + 1
    return out


def _distinct_order_by_fix(query: str, model: "EntityModel"):
    """For `select distinct X from ... order by Y` with Y not selected: (problem order item or None, fix or None).
    OpenJPA ran SELECT DISTINCT X, Y ... ORDER BY Y and dropped the repeated X values from the result (its
    DistinctResultList): one row per X, in the order of its first row. fix = ('group', edits, info): group by X and order
    by min(Y) (max(Y) for desc) - the same rows in the same order (verified on OpenJPA 3.2 and Hibernate 5.6/6.6/7.4) -
    or ('drop', edits, None) for an entity whose joins are all to-one (no entity repeats, DISTINCT changes nothing).
    edits are (start, end, replacement) in the query."""
    m = re.match(r"(\s*select\s+)(distinct)\s+(.*?)\s+from\s+(.*)$", query, re.I | re.S)
    om = re.search(r"\border\s+by\s+(.*)$", m.group(4), re.I | re.S) if m else None
    if not om:
        return None, None
    sel, aliases, bare, exprs = set(), {}, set(), []
    for item in _top_level_split(m.group(3)):
        am = re.match(r"(.*?)\s+(?:as\s+)?(\w+)$", item, re.I | re.S)
        if am and not re.search(r"\bnew\b", item) and not re.fullmatch(r"[\w.]+", item):
            aliases[am.group(2).lower()] = am.group(1).strip()
            item = am.group(1)
        cm = re.match(r"new\s+[\w.]+\s*\((.*)\)$", item, re.I | re.S)
        for x in _top_level_split(cm.group(1)) if cm else [item]:
            exprs.append(x.strip())
            k = re.sub(r"\s+", "", x).lower()
            sel.add(k)
            if re.fullmatch(r"\w+", k):
                bare.add(k)
    # the attributes of entities fetched through a selected one are in the SQL select list too
    for fm in re.finditer(r"\bjoin\s+fetch\s+(\w+)\.[\w.]+\s+(?:as\s+)?(?!(?:left|right|inner|outer|join|where|order|"
                          r"group|having|on|with)\b)(\w+)", m.group(4), re.I):
        if fm.group(1).lower() in bare:
            bare.add(fm.group(2).lower())
    items, problem = [], None                 # (start, end of the expression, expression, desc, selected)
    for a, b in _item_spans(om.group(1), m.start(4) + om.start(1)):
        dm = re.search(r"\s+(asc|desc)(?:\s+nulls\s+(?:first|last))?$|\s+nulls\s+(?:first|last)$", query[a:b], re.I)
        e = a + (dm.start() if dm else b - a)
        o = query[a:e]
        k = re.sub(r"\s+", "", o).lower()
        selected = k in sel or k in aliases or "." in k and k.split(".", 1)[0] in bare and k.count(".") == 1
        items.append((a, e, aliases.get(k, o), bool(dm and (dm.group(1) or "").lower() == "desc"), selected))
        problem = problem or (None if selected else " ".join(o.split()))
    if not problem:
        return None, None
    head = m.group(4)[:om.start()]
    if re.search(r"\bgroup\s+by\b|\bhaving\b|\b(?:count|sum|avg|min|max)\s*\(", m.group(3) + " " + head, re.I) \
            or '"' in query or "\\" in query:
        return problem, None
    jaliases = _jpql_aliases(query, model)

    def basic(expr: str) -> bool:
        paths = re.findall(r"(?<![\w.:])(\w+(?:\.\w+)+)", expr)
        if not paths or re.fullmatch(r"\w+", expr.strip()):
            return False
        for path in paths:
            ft = model.path_type(jaliases, path)
            if not ft or _COLLECTION_RX.match(ft[0]) or re.sub(r"<.*", "", ft[0]).rsplit(".", 1)[-1] in model.fields:
                return False
        return True

    drop = (m.start(2), m.end(2), "")
    if len(exprs) == 1 and exprs[0].lower() in bare and exprs[0] in jaliases:
        if "," in re.split(r"(?i)\b(?:where|join|left|inner|outer)\b", head)[0]:
            return problem, None
        for jm in re.finditer(r"\bjoin\s+(?:fetch\s+)?(\w+(?:\.\w+)+)", query, re.I):
            ft = model.path_type(jaliases, jm.group(1))
            if not ft or _COLLECTION_RX.match(ft[0]):
                return problem, None
        if all(basic(it[2]) for it in items):
            return problem, ("drop", [drop], None)
        return problem, None
    if not all(basic(x) for x in exprs) or not all(basic(it[2]) for it in items if not it[4]):
        return problem, None
    group = []
    for x in exprs:
        if " ".join(x.split()).lower() not in (g.lower() for g in group):
            group.append(" ".join(x.split()))
    at = m.start(4) + om.start()
    edits, order = [drop, (at, at, "group by " + ", ".join(group) + " ")], []
    for a, e, o, desc, selected in items:
        rep = query[a:e] if selected else f"{'max' if desc else 'min'}({query[a:e]})"
        if not selected:
            edits.append((a, e, rep))
        order.append(" ".join(rep.split()) + (" desc" if desc else ""))
    return problem, ("group", edits, {"group": group, "order": ", ".join(order), "from": " ".join(head.split()),
                                      "ties": sum(1 for it in items if not it[4]) > 1})


def _method_return_type(t: str, e: int) -> str | None:
    """The return type of the method declared after the annotation whose closing parenthesis is at e."""
    i = e + 1
    while True:
        am = re.match(r"\s*@[\w.]+\s*", t[i:])
        if not am:
            break
        i += am.end()
        if t[i:i + 1] == "(":
            j = balanced(t, i)
            if j == -1:
                return None
            i = j + 1
    sig = re.match(r"\s*([^;{}()=@]*?)\b\w+\s*\(", t[i:])
    if not sig:
        return None
    ret = re.sub(r"\b(?:public|protected|abstract|default|static|final|synchronized)\s+", "", sig.group(1))
    return re.sub(r"^\s*<[^<>]*>\s*", "", ret).strip() or None


def _method_returns_page(t: str, e: int) -> bool:
    """The method declared after the annotation whose closing parenthesis is at e returns a Spring Data Page."""
    return bool(re.search(r"(?<![\w.])Page\s*<", _method_return_type(t, e) or ""))


def fix_distinct_order_by(root: Path, apply: bool = True) -> tuple[list[str], list[str]]:
    """JPQL `select distinct X ... order by Y` with Y not selected: OpenJPA added Y to the SELECT and dropped the repeated
    X values from the result (one row per X, in the order of its first row - verified on 3.2), Hibernate sends the query
    as written and the database rejects it (DB2 SQL0214N, H2 'Order by expression must be in the result list').
    Rewritten to the query that returns OpenJPA's result: scalar selects `group by X order by min(Y)` (max for desc),
    entities whose joins are all to-one lose the DISTINCT (it changed nothing). A Spring Data Page query gets the
    count query Spring Data derived from the DISTINCT query. Others (entities over collection joins, aggregates,
    entity-valued paths) are reported."""
    changes, todo = [], []
    model = None
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"(?i)\bdistinct\b", t) or not _QUERY_START_RX.search(t):
            continue
        model = model or EntityModel(root)
        edits, pos = [], 0
        while True:
            qm = _QUERY_START_RX.search(t, pos)
            if not qm:
                break
            e = balanced(t, qm.end() - 1)
            if e == -1:
                break
            span, pos = t[qm.end():e], e
            if "Native" in qm.group(0) or re.search(r"nativeQuery\s*=\s*true", span):
                continue
            lits = _query_argument_literals(span)
            query, offs = "", []
            for a, b, txt in lits:
                offs.append(len(query))
                query += txt + " "
            problem, fix = _distinct_order_by_fix(query, model)
            if not problem:
                continue
            line = t.count("\n", 0, qm.start()) + 1
            where = f"{rel(p, root)}:{line}"

            def at(q: int):
                for (a, b, txt), o in zip(lits, offs):
                    if o <= q <= o + len(txt):
                        return qm.end() + a + (q - o)
                return None

            fedits = []
            for n, (q0, q1, rep) in enumerate(fix[1] if fix and apply else []):
                f0, f1 = at(q0), at(q1)
                if f0 is None or f1 is None or f1 - f0 != q1 - q0:
                    fedits = []
                    break
                if n == 0 and t[f1:f1 + 1] == " ":
                    f1 += len(t[f1:]) - len(t[f1:].lstrip(" "))
                fedits.append((f0, f1, rep))
            if not fedits:
                todo.append(f"{where}: JPQL `select distinct ... order by {problem}` - {problem} is not selected: OpenJPA "
                            f"added it to the SELECT, Hibernate sends the query as written and the database rejects it "
                            f"(DB2 SQL0214N) - select it as well or order by a selected value")
                continue
            kind, _, info = fix
            edits += fedits
            if kind == "drop":
                changes.append(f"{where}: JPQL `select distinct ... order by {problem}` -> `select ...` without distinct "
                               f"(only to-one joins: every row is a distinct entity) - Hibernate sends DISTINCT with ORDER BY "
                               f"of an unselected value to the database, which rejects it")
                continue
            msg = (f"{where}: JPQL `select distinct ... order by {problem}` -> `group by {', '.join(info['group'])} order by "
                   f"{info['order']}` (one row per distinct value in the order of its first row, OpenJPA's result"
                   + (" - values that tie on the first sort key are ordered by the group's min/max of the next"
                      if info["ties"] else "")
                   + ") - Hibernate sends DISTINCT with ORDER BY of an unselected value to the database, which rejects it")
            if qm.group(0).startswith("@Query") and not re.search(r"\bcount(?:Query|Projection|Name)\s*=", span) \
                    and _method_returns_page(t, e):
                if len(info["group"]) == 1:
                    count = f"select count(distinct {info['group'][0]}) from {info['from']}"
                    k = e
                    while t[k - 1].isspace():
                        k -= 1
                    edits.append((k, k, f', countQuery = "{count}"'))
                    if not re.match(r"\s*(?:value|query)\s*=", span):
                        first = qm.end() + len(span) - len(span.lstrip())
                        edits.append((first, first, "value = "))
                    msg += f"; countQuery `{count}` for the Page total (the count Spring Data derived from the DISTINCT query)"
                else:
                    todo.append(f"{where}: the Page query now groups by {', '.join(info['group'])} - give it a countQuery "
                                f"(Spring Data derives the count from the grouped query: the number of groups, or the rows of "
                                f"a single group)")
            changes.append(msg)
        if edits:
            new = t
            for a, b, rep in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
                new = new[:a] + rep + new[b:]
            write_file(p, new)
    return changes, todo


def check_distinct_order_by(root: Path) -> list[str]:
    """Every `select distinct ... order by <not selected>` (nothing changed)."""
    return fix_distinct_order_by(root, apply=False)[1]


# ---- avg() of whole-number attributes: OpenJPA kept the attribute's type, Hibernate returns a Double -------------------
# Verified with OpenJPA 3.2 and Hibernate 5.6/6.6/7.4: OpenJPA returned the average of an Integer attribute (7 and 8) as
# Integer 7 - the fraction cut off; Long and Short attributes likewise - Hibernate as Double 7.5, so (Integer) casts,
# createQuery(q, Integer.class) and `select new Dto(..., avg(x))` (OpenJPA only found constructors taking the
# attribute's type, Number or Object) fail. Hibernate also averages a whole-number column as a double on DB2 (5.6:
# AvgWithArgumentCastFunction, 6+: avg_castingNonDoubleArguments), where OpenJPA's plain AVG of an INTEGER column was an
# INTEGER, in comparisons as well. cast(avg(x) as integer) has OpenJPA's type on every version and, on DB2 (its cast
# cuts the fraction off too), OpenJPA's value; H2 rounds instead. Spring Data converts a Double to a declared Integer/
# Long/Short return type (also Optional and List elements) by cutting the fraction off - OpenJPA's value on every
# database - so a repository query that selects only the average for such a method stays as it is.
_AVG_CAST = {"Integer": "integer", "int": "integer", "Long": "long", "long": "long", "Short": "short", "short": "short"}
_SPRING_CONVERTS_AVG = re.compile(r"(?:(?:Optional|List)<)?(?:Integer|int|Long|long|Short|short|BigInteger)>?")
_FRACTION_CLASS = re.compile(r"(?:java\.lang\.)?(?:Double|double|Float|float)|(?:java\.math\.)?BigDecimal")


def _jpql_select_list(q: str):
    """(start, end) of the top-level select list of a JPQL query (string literals masked), or None."""
    m = re.match(r"\s*select\s+(?:distinct\s+)?", q, re.I)
    if not m:
        return None
    depth = 0
    for i in range(m.end(), len(q)):
        depth += (q[i] == "(") - (q[i] == ")")
        if depth == 0 and q[i] in "fF" and not (q[i - 1].isalnum() or q[i - 1] in "_.") and re.match(r"from\b", q[i:], re.I):
            return m.end(), i
    return None


def _avg_occurrences(query: str, model: "EntityModel") -> list[dict]:
    """avg(<whole-number attribute>) of a JPQL query that is not cast yet: start/end of avg(...), path, attribute type,
    cast target and, inside the top-level select list, item = (index, number of items, the item is the average alone)
    and ctor = True inside `new X(...)`."""
    q = _mask_jpql_strings(query)
    aliases = _jpql_aliases(query, model)
    sel = _jpql_select_list(q)
    items = _item_spans(q[sel[0]:sel[1]], sel[0]) if sel else []
    out = []
    for m in re.finditer(r"(?<![\w.])avg\s*\(", q, re.I):
        close = _match_close(q, m.end() - 1)
        am = re.fullmatch(r"\s*(?:distinct\s+)?([A-Za-z_]\w*(?:\.\w+)+)\s*", q[m.end():close], re.I)
        if not am or q[close:close + 1] != ")" or re.search(r"(?i)\bcast\s*\(\s*$", q[:m.start()]):
            continue
        ft = model.path_type(aliases, am.group(1))
        typ = (ft[0] if ft else "").replace("java.lang.", "")
        if typ not in _AVG_CAST:
            continue
        occ = {"start": m.start(), "end": close + 1, "path": am.group(1), "type": typ, "target": _AVG_CAST[typ],
               "item": None, "ctor": False}
        k = next((n for n, (a, b) in enumerate(items) if a <= m.start() < b), None)
        if k is not None:
            a, b = items[k]
            item = q[a:b]
            al = re.search(r"\)\s+(?:as\s+)?\w+$", item, re.I)
            bare = item[:al.start() + 1] if al else item
            occ["item"] = (k, len(items), " ".join(bare.split()) == " ".join(q[m.start():close + 1].split()))
            occ["ctor"] = bool(re.match(r"new\s+[\w.]+\s*\(", item, re.I))
        out.append(occ)
    return out


def _typed_query_uses(root: Path) -> dict[str, set]:
    """createNamedQuery("name", X.class) / createQuery(CONSTANT, X.class) / createNativeQuery(CONSTANT) / @Query(CONSTANT)
    anywhere in the sources: {query name or constant: {result class, '' when untyped, 'native', '@Query'}}."""
    out: dict[str, set] = {}
    for p in java_sources(root):
        raw = read(p) or ""
        t = java_code_mask(raw)
        for m in re.finditer(r"\.\s*create(Named|Native)?Query\s*\(\s*", t):
            k = m.end()
            if raw[k:k + 1] == '"':
                e = skip_java_literal(raw, k)
                key = raw[k + 1:e - 1]
            else:
                im = re.match(r"(?:[\w$]+\.)*([\w$]+)\s*(?=[,)])", t[k:])
                if not im:
                    continue
                key, e = im.group(1), k + im.end()
            cm = re.match(r"\s*,\s*([\w.]+)\s*\.\s*class\s*\)", t[e:])
            out.setdefault(key, set()).add("native" if m.group(1) == "Native" else cm.group(1) if cm else "")
        for m in re.finditer(r"@(?:[\w.]+\.)?Query\s*\(\s*(?:value\s*=\s*)?(?:[\w$]+\.)*([A-Za-z_$][\w$]*)\s*[,)]", t):
            out.setdefault(m.group(1), set()).add("@Query")
    return out


def _avg_result_target(occ: dict, route: tuple) -> str | None:
    """Cast target for an average in the select list, by how the query is run: ('query', result class or None),
    ('repository', declared return type), ('named' / 'constant', {result classes of its createNamedQuery / createQuery
    uses})."""
    kind, info = route
    if occ["ctor"]:
        return occ["target"]
    if kind == "repository":
        ret = re.sub(r"\s+|java\.lang\.|java\.util\.|java\.math\.", "", info or "")
        if occ["item"][1] == 1 and occ["item"][2] and _SPRING_CONVERTS_AVG.fullmatch(ret):
            return None
        return occ["target"]
    classes = ({info} if info else set()) if kind == "query" else set(info or ())
    if "@Query" in classes or any(_FRACTION_CLASS.fullmatch(c) for c in classes if occ["item"][1] == 1):
        return None
    whole = {_AVG_CAST.get(c.replace("java.lang.", "")) for c in classes} - {None}
    return next(iter(whole)) if occ["item"][1] == 1 and len(whole) == 1 else occ["target"]


def _avg_query_edits(query: str, model: "EntityModel", route: tuple, db2: bool) -> tuple[list, list[str]]:
    """Edits (position, insert) wrapping the averages of one query in cast(... as T), and their descriptions."""
    edits, what = [], []
    if route[0] == "constant" and (not route[1] or route[1] & {"native", "@Query"}):
        return edits, what          # a constant counts as JPQL only when it is passed to createQuery
    for occ in _avg_occurrences(query, model):
        target = _avg_result_target(occ, route) if occ["item"] else (occ["target"] if db2 else None)
        if not target:
            continue
        edits += [(occ["start"], "cast("), (occ["end"], f" as {target})")]
        what.append(f"avg({occ['path']}) -> cast(avg({occ['path']}) as {target})"
                    + ("" if occ["item"] else " in a comparison"))
    return edits, what


_AVG_WHY = ("OpenJPA returned the average of a whole-number attribute as that type with the fraction cut off, Hibernate "
            "returns a Double ((Integer) casts, typed queries and `new Dto(...)` fail); the value is OpenJPA's on DB2, whose "
            "cast cuts the fraction off as well (H2 rounds)")
_AVG_WHY_DB2 = ("on DB2 OpenJPA's AVG of a whole-number column was a whole number, Hibernate averages it as a double")


def fix_jpql_avg_types(root: Path) -> tuple[list[str], list[str]]:
    """JPQL avg() of Integer/Long/Short attributes (projects migrated from OpenJPA): wrapped in cast(... as integer|long|
    short) where the result is read - in createQuery / @NamedQuery / orm.xml queries and query constants, and in
    repository queries unless Spring Data converts the result to the declared type itself - and, on DB2, in
    comparisons."""
    changes: list[str] = []
    model = uses = db2 = None
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"(?i)\bavg\s*\(", t):
            continue
        if model is None:
            model, uses, db2 = EntityModel(root), _typed_query_uses(root), _uses_db2(root)
        sites = []                     # (literals [(start, end, text)] in t, route, line)
        pos = 0
        while True:
            qm = _QUERY_START_RX.search(t, pos)
            if not qm:
                break
            e = balanced(t, qm.end() - 1)
            if e == -1:
                break
            span, pos = t[qm.end():e], e
            if "Native" in qm.group(0) or re.search(r"nativeQuery\s*=\s*true", span):
                continue
            lits = [(qm.end() + a, qm.end() + b, x) for a, b, x in _query_argument_literals(span)]
            if qm.group(0).startswith("@Query"):
                route = ("repository", _method_return_type(t, e))
            elif qm.group(0).startswith("@NamedQuery"):
                nm = re.search(r"\bname\s*=\s*\"([^\"]+)\"", span)
                route = ("named", uses.get(nm.group(1), set()) if nm else set())
            else:
                cm = re.search(r",\s*([\w.]+)\s*\.\s*class\s*$", span)
                route = ("query", cm.group(1) if cm else None)
            sites.append((lits, route, t.count("\n", 0, qm.start()) + 1))
        for m in re.finditer(r"\bstatic\s+final\s+String\s+(\w+)\s*=\s*((?:\"(?:\\.|[^\"\\])*\"|\"\"\".*?\"\"\"|\s|\+)+);",
                             t, re.S):
            lits = [(m.start(2) + lm.start(g), m.start(2) + lm.end(g), lm.group(g))
                    for lm in re.finditer(r'"""(.*?)"""|"((?:\\.|[^"\\])*)"', m.group(2), re.S)
                    for g in [1 if lm.group(1) is not None else 2]]
            sites.append((lits, ("constant", uses.get(m.group(1), set())), t.count("\n", 0, m.start()) + 1))
        edits = []
        for lits, route, line in sorted(sites, key=lambda x: x[2]):
            query, offs = "", []
            for a, b, txt in lits:
                offs.append(len(query))
                query += txt + " "
            if not re.search(r"(?i)\bavg\s*\(", query) or not re.match(r"\s*select\b", query, re.I):
                continue
            qedits, what = _avg_query_edits(query, model, route, db2)
            fedits = []
            for q, ins in qedits:
                f = next((a + (q - o) for (a, b, txt), o in zip(lits, offs) if o <= q <= o + len(txt)), None)
                if f is None:
                    fedits = []
                    break
                fedits.append((f, ins))
            if fedits:
                edits += fedits
                why = _AVG_WHY if any("comparison" not in w for w in what) else _AVG_WHY_DB2
                changes.append(f"{rel(p, root)}:{line}: JPQL {'; '.join(what)} - {why}")
        if edits:
            new = t
            for f, ins in sorted(edits, key=lambda x: x[0], reverse=True):
                new = new[:f] + ins + new[f:]
            write_file(p, new)
    for p in walk(root):
        if not (p.name == "orm.xml" or (p.suffix == ".xml" and "<named-query" in (read(p) or ""))):
            continue
        t = read(p) or ""
        if not re.search(r"(?i)\bavg\s*\(", t):
            continue
        if model is None:
            model, uses, db2 = EntityModel(root), _typed_query_uses(root), _uses_db2(root)
        edits = []
        for m in re.finditer(r"<named-query\b[^>]*\bname\s*=\s*\"([^\"]+)\"[^>]*>\s*<query>(\s*(?:<!\[CDATA\[)?)(.*?)(?:\]\]>\s*)?</query>",
                             t, re.S):
            qedits, what = _avg_query_edits(m.group(3), model, ("named", uses.get(m.group(1), set())), db2)
            if qedits:
                edits += [(m.start(3) + q, ins) for q, ins in qedits]
                why = _AVG_WHY if any("comparison" not in w for w in what) else _AVG_WHY_DB2
                changes.append(f"{rel(p, root)}:{t.count(chr(10), 0, m.start()) + 1}: named query {m.group(1)}: "
                               f"{'; '.join(what)} - {why}")
        if edits:
            new = t
            for f, ins in sorted(edits, key=lambda x: x[0], reverse=True):
                new = new[:f] + ins + new[f:]
            write_file(p, new)
    return changes, []


# ---- JPQL query sites and their top-level joins -----------------------------------------------------------------------
def _annotated_method(t: str, mask: str, ann_start: int, e: int) -> dict:
    """The method an annotation (from ann_start to its closing parenthesis e) belongs to: ret (declared return type or
    None), name, params (text of the parameter list), region (start of the member, after the previous ';', '{' or '}')
    and sig (end of its annotations)."""
    r = ann_start
    while True:     # back over the member's other annotations: `{`/`}` of `@QueryHints({...})` are inside parentheses
        r = max(mask.rfind(";", 0, r), mask.rfind("{", 0, r), mask.rfind("}", 0, r))
        if r < 0 or mask.count("(", r + 1, ann_start) == mask.count(")", r + 1, ann_start):
            break
    region = r + 1
    i = e + 1
    while True:
        am = re.match(r"\s*@[\w.]+\s*", mask[i:])
        if not am:
            break
        i += am.end()
        if mask[i:i + 1] == "(":
            i = _match_close(mask, i) + 1
    sig = re.match(r"\s*([^;{}()=@]*?)\b(\w+)\s*\(", mask[i:])
    if not sig:
        return {"ret": None, "name": None, "params": "", "region": region, "sig": i}
    o = i + sig.end() - 1
    c = _match_close(mask, o)
    ret = re.sub(r"\b(?:public|protected|abstract|default|static|final|synchronized)\s+", "", sig.group(1))
    return {"ret": re.sub(r"^\s*<[^<>]*>\s*", "", ret).strip() or None, "name": sig.group(2), "params": t[o + 1:c],
            "region": region, "sig": i}


_CONSTANT_RX = re.compile(r"\bstatic\s+final\s+String\s+(\w+)\s*=\s*((?:\"(?:\\.|[^\"\\])*\"|\"\"\".*?\"\"\"|\s|\+)+);", re.S)


def _jpql_sites(t: str, uses: dict | None = None) -> list[dict]:
    """The JPQL queries of a Java source in source order: @Query value ('repository') and countQuery ('count'),
    @NamedQuery ('named'), createQuery(...) literals ('query') and, with uses (_typed_query_uses), static final String
    constants ('constant'). Each: lits [(start, end, text)] in t, query (the literals joined by spaces), offs, line,
    ann (start, end) of the annotation / of `.createQuery(...)`; 'repository'/'count' also ret, name, params, region,
    sig (_annotated_method); 'query' cls (result class or None); 'named'/'constant' name."""
    sites, mask, pos = [], None, 0
    while True:
        qm = _QUERY_START_RX.search(t, pos)
        if not qm:
            break
        e = balanced(t, qm.end() - 1)
        if e == -1:
            break
        span, pos = t[qm.end():e], e
        if "Native" in qm.group(0) or re.search(r"nativeQuery\s*=\s*true", span):
            continue
        site = {"lits": [(qm.end() + a, qm.end() + b, x) for a, b, x in _query_argument_literals(span)],
                "line": t.count("\n", 0, qm.start()) + 1, "ann": (qm.start(), e + 1)}
        if qm.group(0).startswith("@Query"):
            mask = mask if mask is not None else java_code_mask(t)
            site.update(kind="repository", **_annotated_method(t, mask, qm.start(), e))
            cq = re.search(r"\bcountQuery\s*=\s*", span)
            if cq:
                rest = java_code_mask(span)[cq.end():]
                stop = next((k for k in range(len(rest)) if rest[k] == "," and rest[:k].count("(") == rest[:k].count(")")),
                            len(rest))
                sites.append(dict(site, kind="count", lits=[(qm.end() + cq.end() + a, qm.end() + cq.end() + b, x) for a, b, x
                                                            in _query_argument_literals(span[cq.end():cq.end() + stop])]))
        elif qm.group(0).startswith("@NamedQuery"):
            nm = re.search(r"\bname\s*=\s*\"([^\"]+)\"", span)
            site.update(kind="named", name=nm.group(1) if nm else None)
        else:
            cm = re.search(r",\s*([\w.]+)\s*\.\s*class\s*$", span)
            site.update(kind="query", cls=cm.group(1) if cm else None)
        sites.append(site)
    if uses is not None:
        for m in _CONSTANT_RX.finditer(t):
            lits = [(m.start(2) + lm.start(g), m.start(2) + lm.end(g), lm.group(g))
                    for lm in re.finditer(r'"""(.*?)"""|"((?:\\.|[^"\\])*)"', m.group(2), re.S)
                    for g in [1 if lm.group(1) is not None else 2]]
            sites.append({"kind": "constant", "name": m.group(1), "lits": lits, "line": t.count("\n", 0, m.start()) + 1,
                          "ann": (m.start(), m.end())})
    for site in sites:
        site["query"], site["offs"] = "", []
        for a, b, txt in site["lits"]:
            site["offs"].append(len(site["query"]))
            site["query"] += txt + " "
    return sorted(sites, key=lambda x: x["ann"][0])


def _site_pos(site: dict, q: int):
    """Source position of offset q in site['query'] (None between two literals)."""
    for (a, b, txt), o in zip(site["lits"], site["offs"]):
        if o <= q <= o + len(txt):
            return a + (q - o)
    return None


def _site_edits(site: dict, edits) -> list | None:
    """(query start, query end, replacement) -> source edits; None when one of them spans two literals."""
    out = []
    for a, b, rep in edits:
        f0, f1 = _site_pos(site, a), _site_pos(site, b)
        if f0 is None or f1 is None or f1 - f0 != b - a:
            return None
        out.append((f0, f1, rep))
    return out


_JPQL_JOIN_RX = re.compile(r"\b(?:(?:left|right)\s+(?:outer\s+)?|inner\s+)?join\s+(fetch\s+)?([A-Za-z_]\w*(?:\.\w+)+)"
                           r"(?:\s+(?:as\s+)?(?!(?:left|right|inner|outer|cross|join|where|order|group|having|on|with|fetch)"
                           r"\b)([A-Za-z_]\w*))?", re.I)


def _jpql_shape(query: str, model: "EntityModel") -> dict | None:
    """The top-level parts of a JPQL select (string literals masked in q): select (start, end) of the select list,
    distinct (start, end) or None, items, bare (aliases selected as they are, also as constructor arguments), single
    (the alias when it is the only item), from, order (start of a top-level order by or None), grouped, and joins:
    start, end, path, owner, alias, fetch (start, end of 'fetch ') or None, collection, available (the owner is
    selected or fetched through a selected owner - Hibernate fetches only for those)."""
    q = _mask_jpql_strings(query)
    m = re.match(r"\s*select\s+(distinct\s+)?", q, re.I)
    sel = _jpql_select_list(q)
    if not m or not sel:
        return None
    depth, d = [], 0
    for ch in q:
        depth.append(d)
        d += (ch == "(") - (ch == ")")
    items = _item_spans(q[sel[0]:sel[1]], sel[0])
    bare = set()
    for a, b in items:
        cm = re.match(r"new\s+[\w.]+\s*\(", q[a:b], re.I)
        parts = _item_spans(q[a + cm.end():b - 1], a + cm.end()) if cm and q[b - 1] == ")" else [(a, b)]
        bare |= {q[x:y] for x, y in parts if re.fullmatch(r"[A-Za-z_]\w*", q[x:y])}
    single = q[items[0][0]:items[0][1]] if len(items) == 1 and q[items[0][0]:items[0][1]] in bare else None
    top = [x for x in re.finditer(r"\b(order\s+by|group\s+by|having)\b", q[sel[1]:], re.I) if depth[sel[1] + x.start()] == 0]
    order = next((sel[1] + x.start() for x in top if x.group(1).lower().startswith("order")), None)
    aliases = _jpql_aliases(query, model)
    joins, avail = [], set(bare)
    for jm in _JPQL_JOIN_RX.finditer(q, sel[1]):
        if depth[jm.start()] != 0:
            continue
        owner = jm.group(2).split(".", 1)[0]
        ft = model.path_type(aliases, jm.group(2))
        ok = owner in avail
        if jm.group(1) and ok and jm.group(3):
            avail.add(jm.group(3))
        joins.append({"start": jm.start(), "end": jm.end(), "path": jm.group(2), "owner": owner, "alias": jm.group(3),
                      "fetch": (jm.start(1), jm.end(1)) if jm.group(1) else None,
                      "collection": bool(ft and _COLLECTION_RX.match(ft[0])), "available": ok})
    return {"q": q, "select": sel, "distinct": (m.start(1), m.end(1)) if m.group(1) else None, "items": items,
            "bare": bare, "single": single, "from": sel[1], "order": order, "joins": joins,
            "grouped": any(not x.group(1).lower().startswith("order") for x in top)}


def _collection_fetch(sh: dict | None) -> bool:
    """A select of one entity that fetches a collection (Hibernate returns it once per row of the collection on 5.x)."""
    return bool(sh and sh["single"] and not sh["grouped"]
                and any(j["fetch"] and j["available"] and j["collection"] for j in sh["joins"]))


# ---- query hints (Spring Data @QueryHints, @NamedQuery hints, setHint) ---------------------------------------------------
_QUERY_HINTS_FQN = "org.springframework.data.jpa.repository.QueryHints"


_PASS_DISTINCT_CONST = r"(?:[\w.]*\.)?(?:HINT_)?PASS_DISTINCT_THROUGH\b"


def _hint_rx(name: str) -> str:
    nm = (rf"(?:\"{re.escape(name)}\"|{_PASS_DISTINCT_CONST})" if name == "hibernate.query.passDistinctThrough"
          else rf"\"{re.escape(name)}\"")
    return rf"@(?:[\w.]+\.)?QueryHint\s*\(\s*name\s*=\s*{nm}\s*,\s*value\s*=\s*\"[^\"]*\"\s*\)"


def _annotation_args(mask: str, a: int, b: int) -> list[tuple[int, int]]:
    """(start, end) of the top-level arguments of an annotation whose argument text is mask[a:b]."""
    out, depth, start = [], 0, a
    for k in range(a, b + 1):
        ch = mask[k] if k < b else ","
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        elif ch == "," and depth == 0:
            if mask[start:k].strip():
                out.append((start, k))
            start = k + 1
    return out


def _annotation_value(mask: str, a: int, b: int, name: str) -> tuple[int, int] | None:
    """(start, end) of the value of argument name (or of the single unnamed argument for 'value') of an annotation whose
    argument text is mask[a:b]."""
    for x, y in _annotation_args(mask, a, b):
        am = re.match(r"\s*(\w+)\s*=(?!=)\s*", mask[x:y])
        if am and am.group(1) == name:
            return x + am.end(), y
        if not am and name == "value":
            return x + len(mask[x:y]) - len(mask[x:y].lstrip()), y
    return None


def _array_add(t: str, mask: str, a: int, b: int, element: str) -> tuple[int, int, str] | None:
    """Edit adding element to the annotation array value t[a:b] - `{...}` or a single annotation."""
    v = mask[a:b].strip()
    a += len(mask[a:b]) - len(mask[a:b].lstrip())
    if v.startswith("{"):
        close = _match_close(mask, a)
        return (close, close, (", " if mask[a + 1:close].strip() else "") + element)
    if v.startswith("@"):
        end = a + len(v)
        return (a, end, "{" + t[a:end] + ", " + element + "}")
    return None


def _project_persistence_pkg(root: Path) -> str:
    """jakarta.persistence or javax.persistence, as the project's sources use it (a repository interface may import
    neither)."""
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        m = re.search(r"\b(jakarta|javax)\.persistence\.", t)
        if m:
            return m.group(1) + ".persistence"
    return "javax.persistence"


def _repository_hint_edit(t: str, site: dict, name: str, value: str, imports: set, pkg: str) -> tuple | None:
    """Edit adding @QueryHint(name, value) to the repository method of site - into its @QueryHints or as a new
    @QueryHints before its @Query; None when the method has that hint already. pkg: the project's persistence
    package."""
    mask = java_code_mask(t)
    hint = f'@{_type_ref(t, pkg + ".QueryHint", imports)}(name = "{name}", value = "{value}")'
    if re.search(_hint_rx(name), t[site["region"]:site["sig"]]):
        return None
    hm = re.search(r"@(?:[\w.]+\.)?QueryHints\s*\(", mask[site["region"]:site["sig"]])
    if hm:
        o = site["region"] + hm.end() - 1
        c = _match_close(mask, o)
        val = _annotation_value(mask, o + 1, c, "value")
        if val:
            return _array_add(t, mask, val[0], val[1], hint)
        return (c, c, (", " if mask[o + 1:c].strip() else "") + f"value = {hint}")
    line_start = t.rfind("\n", 0, site["ann"][0]) + 1
    indent = re.match(r"[ \t]*", t[line_start:]).group(0)
    return (site["ann"][0], site["ann"][0], f"@{_type_ref(t, _QUERY_HINTS_FQN, imports)}({hint})\n{indent}")


def _named_hint_edit(t: str, site: dict, name: str, value: str, imports: set, pkg: str) -> tuple | None:
    """Edit adding @QueryHint(name, value) to the hints of a @NamedQuery; None when it has that hint already."""
    a, b = site["ann"]
    if re.search(_hint_rx(name), t[a:b]):
        return None
    hint = f'@{_type_ref(t, pkg + ".QueryHint", imports)}(name = "{name}", value = "{value}")'
    mask = java_code_mask(t)
    o = a + mask[a:b].index("(")
    val = _annotation_value(mask, o + 1, b - 1, "hints")
    if val:
        return _array_add(t, mask, val[0], val[1], hint)
    k = b - 1
    while t[k - 1].isspace():
        k -= 1
    return (k, k, f", hints = {hint}")


def _query_hint_edit(t: str, site: dict, name: str, java_value: str) -> tuple | None:
    """Edit chaining .setHint(name, value) to a createQuery(...) call; None when it is there already."""
    e = site["ann"][1]
    if re.match(rf"(?:\s*\.\s*setHint\s*\([^;]*?\))*\s*\.\s*setHint\s*\(\s*\"{re.escape(name)}\"", t[e:]):
        return None
    return (e, e, f'.setHint("{name}", {java_value})')


def _apply_edits(t: str, edits: list) -> str:
    for a, b, rep in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        t = t[:a] + rep + t[b:]
    return t


def _with_imports(t: str, imports: set) -> str:
    for fq in sorted(imports):
        t = add_import(t, fq)
    return t


# ---- orm.xml named queries and the files holding JPQL -------------------------------------------------------------------
_XML_QUERY_RX = re.compile(r"<named-query\b[^>]*\bname\s*=\s*\"([^\"]+)\"[^>]*>(?:\s*<description>.*?</description>)?\s*<query>"
                           r"(\s*(?:<!\[CDATA\[)?)(.*?)(?:\]\]>\s*)?</query>", re.S)


def _xml_query_sites(t: str) -> list[dict]:
    """The <named-query> queries of an orm.xml as sites ('xml'): name, lits, query, offs, line, ann (start of
    <named-query>, end of </query>)."""
    return [{"kind": "xml", "name": m.group(1), "lits": [(m.start(3), m.end(3), m.group(3))], "query": m.group(3) + " ",
             "offs": [0], "line": t.count("\n", 0, m.start()) + 1, "ann": (m.start(), m.end())}
            for m in _XML_QUERY_RX.finditer(t)]


def _query_files(root: Path, needle: str, xml: bool = True):
    """(path, text, sites) of the Java sources (and orm.xml files) whose text matches the regex needle."""
    rx = re.compile(needle, re.I)
    for p in java_sources(root):
        t = read(p) or ""
        if rx.search(t):
            yield p, t, _jpql_sites(t)
    if xml:
        for p in walk(root):
            if p.suffix == ".xml" and "/target/" not in p.as_posix():
                t = read(p) or ""
                if "<named-query" in t and rx.search(t):
                    yield p, t, _xml_query_sites(t)


def _named_query_texts(root: Path) -> dict[str, str]:
    """Named query name -> JPQL (@NamedQuery and orm.xml)."""
    out = {}
    for p, t, sites in _query_files(root, r"NamedQuery|<named-query"):
        for s in sites:
            if s["kind"] in ("named", "xml") and s.get("name"):
                out[s["name"]] = s["query"]
    return out


def _clause_edits(s: dict, q: str, spans) -> list | None:
    """Source edits removing the query spans (start, end) with the whitespace before them (after them, where that
    whitespace is in another literal); None when one of them cannot be removed in place."""
    out = []
    for a, b in spans:
        a2, b2 = a, b
        while a2 > 0 and q[a2 - 1].isspace():
            a2 -= 1
        e = _site_edits(s, [(a2, b, "")])
        if e is None:
            while b2 < len(q) and q[b2].isspace():
                b2 += 1
            e = _site_edits(s, [(a, b2, "")])
        if e is None:
            return None
        out += e
    return out


def _alias_used(q: str, alias: str | None, spans, lo: int = 0, hi: int | None = None) -> bool:
    """alias is referenced in q[lo:hi] outside the spans."""
    if not alias:
        return False
    for a, b in spans:
        q = q[:a] + " " * (b - a) + q[b:]
    return bool(re.search(rf"(?<![\w.]){re.escape(alias)}\b", q[lo:len(q) if hi is None else hi]))


def _xml_hint_edit(t: str, site: dict, name: str, value: str) -> tuple | None:
    """Edit adding <hint name value/> to an orm.xml <named-query> (after </query> and <lock-mode>); None when it has
    that hint already."""
    a, b = site["ann"]
    close = t.find("</named-query>", b)
    if close == -1 or re.search(rf"<hint\s+name\s*=\s*\"{re.escape(name)}\"", t[b:close]):
        return None
    lm = re.match(r"\s*<lock-mode>.*?</lock-mode>", t[b:close], re.S)
    pos = b + (lm.end() if lm else 0)
    qpos = t.rfind("<query>", a, b)
    ls = t.rfind("\n", 0, qpos) + 1
    lead = t[ls:qpos]
    return (pos, pos, (f"\n{lead}" if not lead.strip() else "") + f'<hint name="{name}" value="{value}"/>')


# ---- fetch joins: owner not selected, Spring Data 2.7 count queries ------------------------------------------------------
def fix_fetch_joins(root: Path, count_queries: bool = False) -> tuple[list[str], list[str]]:
    """JPQL `join fetch` whose owner is not selected (count(...), single values): OpenJPA left such a fetch join out of
    the SQL altogether (verified: `select count(p) from P p left join fetch p.children` counts each P once, an inner
    fetch join filters nothing), Hibernate 5.6/6.6/7.4 reject the query ("the owner of the fetched association was not
    present in the select list"). The join is removed - unless its alias is used elsewhere: then only `fetch` goes.
    count_queries (the OpenJPA stage, Spring Data 2.7): a Page method whose query fetches gets OpenJPA's count as
    countQuery - Spring Data 2.7 derives `select count(p) ... join fetch` from the query, which Hibernate rejects when
    the repository is created."""
    changes, todo = [], []
    model = None
    for p, t, sites in _query_files(root, r"\bjoin\s+fetch\b"):
        model = model or EntityModel(root)
        edits = []
        for s in sites:
            sh = _jpql_shape(s["query"], model)
            if not sh:
                continue
            where, q = f"{rel(p, root)}:{s['line']}", sh["q"]
            drop = [j for j in sh["joins"] if j["fetch"] and not j["available"]]
            if drop:
                spans = [(j["start"], j["end"]) for j in drop]
                keep = [j for j in drop if _alias_used(q, j["alias"], spans)]
                gone = [j for j in drop if j not in keep]
                fe = _clause_edits(s, q, [(j["start"], j["end"]) for j in gone])
                ke = _site_edits(s, [(j["fetch"][0], j["fetch"][1], "") for j in keep])
                if fe is None or ke is None:
                    todo.append(f"{where}: JPQL `{s['query'][drop[0]['start']:drop[0]['end']]}` - its owner is not "
                                f"selected: OpenJPA left this fetch join out of the SQL, Hibernate rejects the query - "
                                f"remove the join")
                else:
                    edits += fe + ke
                    for j in gone:
                        changes.append(f"{where}: JPQL `{s['query'][j['start']:j['end']]}` removed - its owner is not "
                                       f"selected: OpenJPA left this fetch join out of the SQL, Hibernate rejects the query")
                    for j in keep:
                        changes.append(f"{where}: JPQL `{s['query'][j['start']:j['end']]}` -> without `fetch` - its owner "
                                       f"is not selected, Hibernate rejects the fetch (the join stays: `{j['alias']}` is "
                                       f"used)")
            fetches = [j for j in sh["joins"] if j["fetch"] and j["available"]]
            if not (count_queries and fetches and s["kind"] == "repository"
                    and re.search(r"(?<![\w.])Page\s*<", s.get("ret") or "")
                    and not re.search(r"\bcount(?:Query|Projection|Name)\s*=", t[s["ann"][0]:s["ann"][1]])):
                continue
            if not sh["single"] or sh["grouped"] or '"' in s["query"] or "\\" in s["query"]:
                todo.append(f"{where}: {s.get('name')}() returns a Page of a query with `join fetch` - give it a "
                            f"countQuery without the fetch joins (Spring Data 2.7 derives one with them, which Hibernate "
                            f"rejects)")
                continue
            end = sh["order"] if sh["order"] is not None else len(q)
            fj = [j for j in sh["joins"] if j["fetch"]]
            spans = [(j["start"], j["end"]) for j in fj]
            cut, distinct = [], bool(sh["distinct"])
            for j in fj:
                if _alias_used(q, j["alias"], spans, sh["from"], end):
                    cut.append(j["fetch"])
                    distinct = True
                else:
                    a = j["start"]
                    while a > sh["from"] and q[a - 1].isspace():
                        a -= 1
                    cut.append((a, j["end"]))
            frm = s["query"][sh["from"]:end]
            for a, b in sorted(cut, reverse=True):
                frm = frm[:a - sh["from"]] + frm[b - sh["from"]:]
            frm = re.sub(r"('(?:[^']|'')*')|\s+", lambda m: m.group(1) or " ", frm).strip()
            count = f"select count({'distinct ' if distinct else ''}{sh['single']}) {frm}"
            k = s["ann"][1] - 1
            while t[k - 1].isspace():
                k -= 1
            edits.append((k, k, f', countQuery = "{count}"'))
            first = s["ann"][0] + t[s["ann"][0]:].index("(") + 1
            if not re.match(r"\s*(?:value|query)\s*=", t[first:]):
                first += len(t[first:]) - len(t[first:].lstrip())
                edits.append((first, first, "value = "))
            changes.append(f"{where}: {s.get('name')}() returns a Page of a query with `join fetch` -> countQuery "
                           f"`{count}` - Spring Data 2.7 derives the count with the fetch joins, which Hibernate rejects "
                           f"when the repository is created (OpenJPA left them out of the count)")
        if edits:
            write_file(p, _apply_edits(t, edits))
    return changes, todo


# ---- collection fetch joins: Hibernate 5.6 repeats the entity per collection row ------------------------------------------
_PASS_DISTINCT = "hibernate.query.passDistinctThrough"


def fix_fetch_join_duplicates(root: Path) -> tuple[list[str], list[str]]:
    """Hibernate 5.6 (the OpenJPA stage) returns `select p from P p join fetch p.children` once per child, OpenJPA (and
    Hibernate 6/7) once per P. Hibernate 5's way to get one per entity without sending DISTINCT to the database
    (DB2 rejects DISTINCT over LOB columns and ORDER BY of unselected values): `select distinct` plus the hint
    hibernate.query.passDistinctThrough=false. Undone by fix_fetch_join_distinct on Hibernate 6."""
    changes, todo = [], []
    model, pkg = None, None
    for p, t, sites in _query_files(root, r"\bjoin\s+fetch\b"):
        model = model or EntityModel(root)
        edits, imports = [], set()
        for s in sites + ([x for x in _jpql_sites(t, {}) if x["kind"] == "constant"] if p.suffix == ".java" else []):
            sh = _jpql_shape(s["query"], model) if s["kind"] != "count" else None
            if not _collection_fetch(sh) or sh["distinct"]:
                continue
            where = f"{rel(p, root)}:{s['line']}"
            if s["kind"] == "constant":
                todo.append(f"{where}: {s['name']} fetches a collection - Hibernate 5.6 returns its entity once per "
                            f"collection row (OpenJPA once): `select distinct` and setHint(\"{_PASS_DISTINCT}\", false) "
                            f"where it is run")
                continue
            dist = _site_edits(s, [(sh["select"][0], sh["select"][0], "distinct ")])
            pkg = pkg or _project_persistence_pkg(root)
            hint = (_repository_hint_edit(t, s, _PASS_DISTINCT, "false", imports, pkg) if s["kind"] == "repository" else
                    _named_hint_edit(t, s, _PASS_DISTINCT, "false", imports, pkg) if s["kind"] == "named" else
                    _xml_hint_edit(t, s, _PASS_DISTINCT, "false") if s["kind"] == "xml" else
                    _query_hint_edit(t, s, _PASS_DISTINCT, "false"))
            if not dist or not hint:
                continue
            edits += dist + [hint]
            changes.append(f"{where}: JPQL fetching a collection -> `select distinct` with hint {_PASS_DISTINCT}=false - "
                           f"Hibernate 5.6 returns the entity once per collection row, OpenJPA once (the hint keeps "
                           f"DISTINCT out of the SQL; removed again for Hibernate 6, which returns each entity once)")
        if edits:
            write_file(p, _with_imports(_apply_edits(t, edits), imports))
    return changes, todo


def _remove_hint_at(t: str, h0: int, h1: int) -> tuple | None:
    """Edit removing the @QueryHint at t[h0:h1] from its @QueryHints(...) or `hints = ...` (the whole annotation or
    attribute when it is the only hint)."""
    before, after = t[:h0], t[h1:]
    outer = re.search(r"@(?:[\w.]+\.)?QueryHints\s*\(\s*(?:value\s*=\s*)?\{?\s*$", before)
    tail = re.match(r"\s*\}?\s*\)[ \t]*\n?[ \t]*", after)
    if outer and tail:
        return (outer.start(), h1 + tail.end(), "")
    outer = re.search(r",\s*hints\s*=\s*\{?\s*$", before)
    if outer and not re.match(r"\s*,", after):
        return (outer.start(), h1 + re.match(r"\s*\}?", after).end(), "")
    rm, lm = re.match(r"\s*,\s*", after), re.search(r",\s*$", before)
    if rm:
        return (h0, h1 + rm.end(), "")
    if lm:
        return (h0 - len(lm.group(0)), h1, "")
    return (h0, h1, "") if re.search(r"\{\s*$", before) and re.match(r"\s*\}", after) else None


def _hint_removal(t: str, s: dict) -> tuple | None:
    """Edit removing the hibernate.query.passDistinctThrough hint of site s (fix_fetch_join_duplicates' or the
    project's own, also by its Hibernate 5 constants)."""
    if s["kind"] == "query":
        hm = re.match(rf"\s*\.\s*setHint\s*\(\s*(?:\"hibernate\.query\.passDistinctThrough\"|{_PASS_DISTINCT_CONST})\s*,"
                      r"\s*(?:false|Boolean\.FALSE|\"false\")\s*\)", t[s["ann"][1]:])
        return (s["ann"][1], s["ann"][1] + hm.end(), "") if hm else None
    if s["kind"] == "xml":
        close = t.find("</named-query>", s["ann"][1])
        hm = re.compile(r"\s*<hint\s+name\s*=\s*\"hibernate\.query\.passDistinctThrough\"\s+value\s*=\s*\"false\"\s*/>") \
            .search(t, s["ann"][1], close)
        return (hm.start(), hm.end(), "") if hm and close != -1 else None
    a, b = (s["region"], s["sig"]) if s["kind"] == "repository" else s["ann"]
    hm = re.search(_hint_rx(_PASS_DISTINCT), t[a:b])
    return _remove_hint_at(t, a + hm.start(), a + hm.end()) if hm else None


def _drop_pass_distinct_constants(t: str) -> tuple[str, int]:
    """Hibernate 6 removed QueryHints.HINT_PASS_DISTINCT_THROUGH / PASS_DISTINCT_THROUGH (the hint has no effect
    there): `x.setHint(..)` / `hints.put(..)` statements, chained `.setHint(..)` calls and @QueryHint entries with them
    go. Returns the text and the number of uses removed."""
    n = 0
    value = r"(?:false|true|Boolean\.\w+|\"\w+\")"
    t, k = re.subn(rf"^[ \t]*[\w.()]+\s*\.\s*(?:setHint|put)\s*\(\s*{_PASS_DISTINCT_CONST}\s*,\s*{value}\s*\)\s*;[ \t]*\n",
                   "", t, flags=re.M)
    n += k
    t, k = re.subn(rf"\s*\.\s*setHint\s*\(\s*{_PASS_DISTINCT_CONST}\s*,\s*{value}\s*\)", "", t)
    n += k
    rx = re.compile(rf"@(?:[\w.]+\.)?QueryHint\s*\(\s*name\s*=\s*{_PASS_DISTINCT_CONST}\s*,\s*value\s*=\s*\"[^\"]*\"\s*\)")
    while True:
        hm = rx.search(t)
        e = _remove_hint_at(t, hm.start(), hm.end()) if hm else None
        if not e:
            return t, n
        t = _apply_edits(t, [e])
        n += 1


def fix_fetch_join_distinct(root: Path) -> tuple[list[str], list[str]]:
    """Hibernate 6+: `select distinct p ... join fetch p.children` with hibernate.query.passDistinctThrough=false (the
    Hibernate 5 way to return each entity once) - Hibernate 6 returns each entity once by itself, ignores the hint and
    sends DISTINCT to the database. Both are removed - and, in any project, the uses of the hint's Hibernate 5 constants
    Hibernate 6 removed."""
    changes, todo = [], []
    model = None
    for p, t, sites in _query_files(root, r"passDistinctThrough|PASS_DISTINCT_THROUGH"):
        model = model or EntityModel(root)
        edits = []
        for s in sites:
            sh = _jpql_shape(s["query"], model) if s["kind"] in ("repository", "query", "named", "xml") else None
            if not _collection_fetch(sh) or not sh["distinct"]:
                continue
            hint_edit = _hint_removal(t, s)
            dist = _site_edits(s, [(sh["distinct"][0], sh["distinct"][1], "")])
            if not hint_edit or not dist:
                continue
            edits += dist + [hint_edit]
            changes.append(f"{rel(p, root)}:{s['line']}: JPQL fetching a collection: `select distinct` and hint "
                           f"{_PASS_DISTINCT} removed - Hibernate 6 returns each entity once by itself, ignores the hint "
                           f"and would send DISTINCT to the database")
        new = _apply_edits(t, edits)
        if p.suffix == ".java" and re.search(_PASS_DISTINCT_CONST, java_code_mask(new)):
            new, n = _drop_pass_distinct_constants(new)
            if n:
                changes.append(f"{rel(p, root)}: {n} use(s) of the hint constant PASS_DISTINCT_THROUGH removed - Hibernate 6 "
                               f"dropped the hint and the constant (each entity of a fetch join is returned once)")
            if re.search(_PASS_DISTINCT_CONST, java_code_mask(new)):
                todo.append(f"{rel(p, root)}: PASS_DISTINCT_THROUGH - Hibernate 6 removed this hint constant (the hint "
                            f"has no effect there): remove its uses")
        if new != t:
            if p.suffix == ".java":
                new = drop_unused_imports(new, [_QUERY_HINTS_FQN, "javax.persistence.QueryHint", "jakarta.persistence.QueryHint",
                                                "org.hibernate.jpa.QueryHints", "org.hibernate.annotations.QueryHints"])
            write_file(p, new)
    return changes, todo


# ---- Hibernate 7.4: paged collection fetches and the query plan cache --------------------------------------------------
_PLAN_CACHEABLE = "hibernate.query.plan.cacheable"


def _paged_after(mask: str, call_start: int, call_end: int) -> bool:
    """The query created by the call at mask[call_start:call_end] gets setFirstResult/setMaxResults - chained, or
    through the variable it is assigned to (until the end of the block)."""
    stmt_end = mask.find(";", call_end)
    stmt_end = len(mask) if stmt_end == -1 else stmt_end
    if re.search(r"\.\s*set(?:Max|First)Results?\s*\(", mask[call_end:stmt_end]):
        return True
    stmt_start = max(mask.rfind(";", 0, call_start), mask.rfind("{", 0, call_start), mask.rfind("}", 0, call_start)) + 1
    vm = re.search(r"(\w+)\s*=\s*[\w.]*(?:\(\s*\)\s*)?$", mask[stmt_start:call_start])
    if not vm:
        return False
    depth, k = 0, stmt_end
    while k < len(mask):
        depth += (mask[k] == "{") - (mask[k] == "}")
        if depth < 0:
            break
        k += 1
    return bool(re.search(rf"(?<![\w.]){re.escape(vm.group(1))}\s*\.\s*set(?:Max|First)Results?\s*\(", mask[stmt_end:k]))


def fix_paged_fetch_plan_cache(root: Path) -> tuple[list[str], list[str]]:
    """Hibernate 7.4: once a query that fetches a collection ran without firstResult/maxResults, later runs of the same
    query with them return every row (the cached plan has no pagination - verified with 7.4.15, also through Spring
    Data Page methods; 6.6 is correct). hibernate.query.plan.cacheable=false on the paged queries: they are planned
    for every run."""
    changes = []
    model, pkg, named = None, None, None

    def collection_fetch(query):
        sh = _jpql_shape(query, model)
        return bool(sh and any(j["fetch"] and j["available"] and j["collection"] for j in sh["joins"]))

    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"(?i)\bjoin\s+fetch\b|createNamedQuery", t):
            continue
        model = model or EntityModel(root)
        mask = java_code_mask(t)
        edits, imports = [], set()
        for s in _jpql_sites(t):
            if s["kind"] not in ("repository", "query") or not collection_fetch(s["query"]):
                continue
            if s["kind"] == "repository":
                if not re.search(r"\b(?:Pageable|Limit)\b", s.get("params") or ""):
                    continue
                pkg = pkg or _project_persistence_pkg(root)
                edit = _repository_hint_edit(t, s, _PLAN_CACHEABLE, "false", imports, pkg)
            else:
                edit = _query_hint_edit(t, s, _PLAN_CACHEABLE, "false") if _paged_after(mask, *s["ann"]) else None
            if edit:
                edits.append(edit)
                changes.append(f"{rel(p, root)}:{s['line']}: paged JPQL fetching a collection -> hint {_PLAN_CACHEABLE}="
                               f"false - Hibernate 7.4 ignores firstResult/maxResults for such a query once it ran "
                               f"without them (cached plan) and returns every row")
        for m in re.finditer(r"\.\s*createNamedQuery\s*\(\s*\"([^\"]+)\"", t):
            e = balanced(t, t.index("(", m.start()))
            if e == -1 or not _paged_after(mask, m.start(), e + 1):
                continue
            named = _named_query_texts(root) if named is None else named
            if m.group(1) in named and collection_fetch(named[m.group(1)]):
                edit = _query_hint_edit(t, {"ann": (m.start(), e + 1)}, _PLAN_CACHEABLE, "false")
                if edit:
                    edits.append(edit)
                    changes.append(f"{rel(p, root)}:{t.count(chr(10), 0, m.start()) + 1}: paged named query "
                                   f"{m.group(1)} fetches a collection -> hint {_PLAN_CACHEABLE}=false - Hibernate 7.4 "
                                   f"ignores firstResult/maxResults for such a query once it ran without them")
        if edits:
            write_file(p, _with_imports(_apply_edits(t, edits), imports))
    return changes, []


# ---- bulk update/delete through to-one associations: Hibernate 5.6 writes invalid SQL --------------------------------------
def fix_bulk_implicit_joins(root: Path) -> tuple[list[str], list[str]]:
    """`update Child c set ... where c.parent.name = ?1` / `delete from Child c where c.parent.name = ?1`: OpenJPA and
    Hibernate 6/7 join the parent, Hibernate 5.6 (the OpenJPA stage) writes `update child cross join set ...`, which
    the database rejects. The condition moves into a subquery on the id - the same rows on every version."""
    changes, todo = [], []
    model = None
    for p, t, sites in _query_files(root, r"[\"\s>\[](?:update|delete)\s"):
        model = model or EntityModel(root)
        edits = []
        for s in sites:
            if s["kind"] not in ("repository", "query", "named", "xml"):
                continue
            q = _mask_jpql_strings(s["query"])
            m = re.match(r"\s*update\s+([\w.]+)\s+(?:as\s+)?(?!set\b)(\w+)\s+set\b|\s*delete\s+(?:from\s+)?([\w.]+)\s+(?:as\s+)?"
                         r"(?!where\b)(\w+)\s+where\b", q, re.I)
            if not m:
                continue
            ent, alias = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            cls = model.entity.get(ent.rsplit(".", 1)[-1])
            depth, d = [], 0
            for ch in q:
                depth.append(d)
                d += (ch == "(") - (ch == ")")
            wm = next((x for x in re.finditer(r"\bwhere\b", q, re.I) if depth[x.start()] == 0), None)
            if not cls or not wm:
                continue
            cond0 = wm.end()
            implicit = []
            for pm in re.finditer(rf"(?<![\w.]){re.escape(alias)}\.(\w+)\.(\w+)", q[cond0:]):
                ft = model.field(cls, pm.group(1))
                target = (ft[0] if ft else "").rsplit(".", 1)[-1]
                if target in model.entity.values() and pm.group(2) != model.id_of(target):
                    implicit.append(pm.group(0))
            if not implicit:
                continue
            where = f"{rel(p, root)}:{s['line']}"
            rid = model.id_of(cls)
            a2 = alias + "2"
            while re.search(rf"\b{re.escape(a2)}\b", q):
                a2 += "x"
            end = len(s["query"].rstrip())
            qe = [(cond0, cond0, f" {alias}.{rid} in (select {a2}.{rid} from {ent} {a2} where"), (end, end, ")")]
            qe += [(cond0 + rm.start(), cond0 + rm.end(), a2 + ".")
                   for rm in re.finditer(rf"(?<![\w.]){re.escape(alias)}\.", q[cond0:])]
            fe = _site_edits(s, qe) if rid else None
            if not fe:
                todo.append(f"{where}: bulk JPQL with {implicit[0]} - Hibernate 5.6 cannot join in update/delete: move "
                            f"the condition into a subquery on the id")
                continue
            edits += fe
            changes.append(f"{where}: bulk JPQL `where ... {implicit[0]} ...` -> `where {alias}.{rid} in (select ...)` - "
                           f"Hibernate 5.6 writes invalid SQL for joins in update/delete (OpenJPA and Hibernate 6/7 join)")
        if edits:
            write_file(p, _apply_edits(t, edits))
    return changes, todo

# --- JPQL parameters bound with another type than the attribute's: OpenJPA converted the value, Hibernate rejects it ---

_PARAM_REF_RX = re.compile(r"(?<![\w:]):(\w+)|\?(\d+)")
_JPQL_PATH = r"(?<![\w.:])([A-Za-z_]\w*(?:\.\w+)+)"
_JPQL_CMP = r"(?:<>|!=|<=|>=|=|<|>)"
_JPQL_ENDS = r"\s*(?:$|\)|,|\b(?:and|or|order|group|having|then|else|end|when)\b)"
_JPQL_STARTS = r"(?:^|\(|,|\b(?:and|or|where|when|then|not|having|else|on))\s*$"
_PRIMITIVE_BOX = {"int": "Integer", "long": "Long", "short": "Short", "byte": "Byte", "double": "Double",
                  "float": "Float", "boolean": "Boolean", "char": "Character"}
# (attribute type, argument type) -> conversion of {x}: what OpenJPA did with the value (verified on 3.2 against
# Hibernate 5.6/6.6/7.4, which reject these arguments). Dates are cut to the day in the JVM's time zone, as OpenJPA did.
_PARAM_TEMPORAL = {
    ("LocalDate", "Date"): ("new java.sql.Date({x}.getTime()).toLocalDate()",
                            "{x} == null ? null : new java.sql.Date({x}.getTime()).toLocalDate()"),
    ("LocalDate", "java.sql.Date"): ("{x}.toLocalDate()", "{x}?.toLocalDate()"),
    ("LocalDate", "Timestamp"): ("{x}.toLocalDateTime().toLocalDate()", "{x}?.toLocalDateTime()?.toLocalDate()"),
    ("LocalDate", "Calendar"): ("new java.sql.Date({x}.getTimeInMillis()).toLocalDate()",
                                "{x} == null ? null : new java.sql.Date({x}.getTimeInMillis()).toLocalDate()"),
    ("LocalDate", "LocalDateTime"): ("{x}.toLocalDate()", "{x}?.toLocalDate()"),
    ("LocalDateTime", "Date"): ("new java.sql.Timestamp({x}.getTime()).toLocalDateTime()",
                                "{x} == null ? null : new java.sql.Timestamp({x}.getTime()).toLocalDateTime()"),
    ("LocalDateTime", "Timestamp"): ("{x}.toLocalDateTime()", "{x}?.toLocalDateTime()"),
    ("LocalTime", "Time"): ("{x}.toLocalTime()", "{x}?.toLocalTime()"),
}
# numbers: only Hibernate 5.6 rejects them (6 and 7 convert like OpenJPA)
_PARAM_NUMERIC = {"Integer": "int", "Long": "long", "Short": "short"}
_NUMBER_TYPES = ("Integer", "Long", "Short", "BigDecimal")


def _mask_jpql_strings(q: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", q)


def _param_occurrences(query: str, model: "EntityModel") -> dict[str, list]:
    """JPQL parameter ('name' / '1') -> [(start, end, attribute type or None, compared with `in`, neutral)] per
    occurrence: the type of the path it is compared with (=, <>, <, <=, between, in); neutral for `:p is [not] null`,
    where any type works."""
    aliases = _jpql_aliases(query, model)
    q = _mask_jpql_strings(query)
    out: dict[str, list] = {}
    for m in _PARAM_REF_RX.finditer(q):
        name = m.group(1) or m.group(2)
        before, after = q[:m.start()], q[m.end():]
        path, is_in, neutral = None, False, False
        if re.match(_JPQL_ENDS, after, re.I):
            bm = (re.search(_JPQL_PATH + r"\s*" + _JPQL_CMP + r"\s*$", before)
                  or re.search(_JPQL_PATH + r"\s+(?:not\s+)?between\s+$", before, re.I)
                  or re.search(_JPQL_PATH + r"\s+(?:not\s+)?between\s+(?::\w+|\?\d+)\s+and\s+$", before, re.I))
            im = re.search(_JPQL_PATH + r"\s+(?:not\s+)?in\s*(?:\(\s*)?$", before, re.I)
            if bm:
                path = bm.group(1)
            elif im:
                path, is_in = im.group(1), True
        if not path and re.search(_JPQL_STARTS, before, re.I):
            am = re.match(r"\s*" + _JPQL_CMP + r"\s*([A-Za-z_]\w*(?:\.\w+)+)(?=" + _JPQL_ENDS + ")", after, re.I)
            if am:
                path = am.group(1)
            elif re.match(r"\s*is\s+(?:not\s+)?null\b", after, re.I):
                neutral = True
        if re.search(r"\bcast\s*\(\s*$", before, re.I) and re.match(r"\s+as\s+\w+\s*\)\s*is\s+(?:not\s+)?null\b", after, re.I):
            neutral = True
        typ = None
        if path:
            ft = model.path_type(aliases, path)
            if ft and not _COLLECTION_RX.match(ft[0]) and not (is_in and ft[1]):
                typ = re.sub(r"<.*", "", ft[0]).rsplit(".", 1)[-1]
                typ = _PRIMITIVE_BOX.get(typ, typ)
        out.setdefault(name, []).append((m.start(), m.end(), typ, is_in, neutral))
    return out


def _param_target(occs: list) -> tuple[str, bool] | None:
    """The one attribute type (and `in`) every occurrence of a parameter is compared with, None if unknown or mixed."""
    kinds = {(o[2], o[3]) for o in occs if not o[4]}
    return next(iter(kinds)) if len(kinds) == 1 and None not in {k[0] for k in kinds} else None


def _param_arg_kind(typ: str | None, t: str) -> str | None:
    """Normalized static type of a parameter value: Date (java.util), java.sql.Date, Timestamp, Time, Calendar,
    LocalDateTime, Integer, int, ..., List<Integer>."""
    if not typ:
        return None
    typ = typ.replace(" ", "").replace("java.lang.", "")
    base = re.sub(r"<.*", "", typ)
    simple = base.rsplit(".", 1)[-1]
    if simple in ("List", "Collection", "Set", "ArrayList", "LinkedList", "HashSet", "LinkedHashSet", "TreeSet", "SortedSet"):
        em = re.fullmatch(r"[\w.]+<([\w.]+)>", typ)
        inner = _param_arg_kind(em.group(1), t) if em else None
        return f"List<{inner}>" if inner else None
    if base == "java.sql.Date" or base == "Date" and re.search(r"^\s*import\s+java\.sql\.Date\s*;", t, re.M):
        return "java.sql.Date"
    if simple in ("Calendar", "GregorianCalendar"):
        return "Calendar"
    return simple


def _param_conversion(attr: str, is_in: bool, arg: str | None, hibernate: int, spel: bool) -> str | None:
    """Conversion template of {x} from the argument type to the attribute's (null-safe in the SpEL variant), or None."""
    if not arg or arg == attr:
        return None
    if not is_in and (attr, arg) in _PARAM_TEMPORAL:
        return _PARAM_TEMPORAL[(attr, arg)][1 if spel else 0]
    if hibernate >= 6 or attr not in _NUMBER_TYPES:
        return None
    if is_in:
        em = re.fullmatch(r"List<(\w+)>", arg)
        if not em or em.group(1) == attr or em.group(1) not in _PARAM_NUMERIC or attr not in _PARAM_NUMERIC:
            return None
        if spel:
            return "{x}?.![" + _PARAM_NUMERIC[attr] + "Value()]"
        return "{x}.stream().map(" + em.group(1) + "::" + _PARAM_NUMERIC[attr] + "Value).collect(java.util.stream.Collectors.toList())"
    box = _PRIMITIVE_BOX.get(arg, arg)
    if box not in _NUMBER_TYPES or box == attr:
        return None
    if arg in _PRIMITIVE_BOX:                    # a primitive: no null (SpEL sees it boxed, and has no casts)
        if attr == "BigDecimal":
            return "T(java.math.BigDecimal).valueOf({x})" if spel else "java.math.BigDecimal.valueOf({x})"
        return "{x}." + _PARAM_NUMERIC[attr] + "Value()" if spel else f"({_PARAM_NUMERIC[attr]}) {{x}}"
    if attr == "BigDecimal":
        return ("{x} == null ? null : T(java.math.BigDecimal).valueOf({x}.longValue())" if spel
                else "java.math.BigDecimal.valueOf({x}.longValue())")
    return "{x}?." + _PARAM_NUMERIC[attr] + "Value()" if spel else "{x}." + _PARAM_NUMERIC[attr] + "Value()"


def _string_constants(t: str) -> dict[str, str]:
    """static final String NAME = "..." (+ "...")* of a class."""
    out = {}
    for m in re.finditer(r"\bstatic\s+final\s+String\s+(\w+)\s*=\s*((?:\"(?:\\.|[^\"\\])*\"|\"\"\".*?\"\"\"|\s|\+)+);", t, re.S):
        parts = re.findall(r'"""(.*?)"""|"((?:\\.|[^"\\])*)"', m.group(2), re.S)
        out[m.group(1)] = " ".join(a or b for a, b in parts)
    return out


def _named_queries(root: Path) -> dict[str, str]:
    """name -> JPQL of the @NamedQuery annotations in the sources."""
    out = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        for m in re.finditer(r"@(?:[\w.]+\.)?NamedQuery\s*\(", t):
            e = balanced(t, m.end() - 1)
            if e == -1:
                continue
            span = t[m.end():e]
            nm = re.search(r"\bname\s*=\s*\"([^\"]+)\"", span)
            if nm:
                out[nm.group(1)] = " ".join(x for _, _, x in _query_argument_literals(span))
    return out


def _java_value_type(expr: str, code_before: str, getters: dict) -> tuple[str | None, bool]:
    """(declared type, evaluable twice) of a value passed to setParameter: a variable, this.field, a getter call,
    new X(...), a cast or a whole-number literal. Lambda parameters and other expressions: (None, False)."""
    e = expr.strip()
    if re.fullmatch(r"-?\d+", e):
        return "int", True
    if re.fullmatch(r"-?\d+[lL]", e):
        return "long", True
    m = re.fullmatch(r"(?:this\s*\.\s*)?([A-Za-z_$][\w$]*)", e)
    if m:
        stmt = code_before[max(code_before.rfind(";"), code_before.rfind("{"), code_before.rfind("}")) + 1:]
        v = re.escape(m.group(1))
        if re.search(rf"(?<![\w$]){v}\s*(?:\)\s*)?->|\(\s*(?:[\w$]+(?:\s+|\s*,\s*))*{v}\s*[,)]\s*->", stmt):
            return None, False
        return _declared_type(code_before, m.group(1)), True
    m = re.fullmatch(r"new\s+([\w.]+)\s*\((?:[^()]|\([^()]*\))*\)", e)
    if m:
        return m.group(1), False
    m = re.fullmatch(r"\(\s*([\w.]+)\s*\)\s*([\w$.]+(?:\s*\(\s*\))?)", e)
    if m and m.group(1)[0].isupper():
        return m.group(1), False
    m = re.fullmatch(r"(?:[\w$]+\s*\.\s*)+(get\w+|is\w+)\s*\(\s*\)", e)
    if m:
        return getters.get(m.group(1)), False
    return None, False


def _null_safe(template: str, expr: str, simple: bool, primitive: bool, mask: str) -> str:
    """The conversion applied to expr: as is for primitives, `x == null ? null : ...` for variables, otherwise
    Optional.ofNullable(expr).map(v -> ...).orElse(null) (expr evaluated once)."""
    e = expr.strip()
    if primitive:
        return template.replace("{x}", e)
    if simple:
        return f"{e} == null ? null : {template.replace('{x}', e)}"
    var = next(v for v in ("d", "v", "value", "arg", "arg0", "param0") if not re.search(rf"(?<![\w$]){v}(?![\w$])", mask))
    return f"java.util.Optional.ofNullable({e}).map({var} -> {template.replace('{x}', var)}).orElse(null)"


_QUERY_CHAIN = ("setParameter", "setHint", "setMaxResults", "setFirstResult", "setFlushMode", "setLockMode")


def _chained_set_parameters(mask: str, i: int) -> list[tuple[int, int]]:
    """(open, close parenthesis) of the setParameter(...) calls in the chain of Query calls at mask[i] (.setX(..)...)."""
    out = []
    while True:
        cm = re.match(r"\s*\.\s*(\w+)\s*\(", mask[i:])
        if not cm or cm.group(1) not in _QUERY_CHAIN:
            return out
        o = i + cm.end() - 1
        c = _match_close(mask, o)
        if c < o:
            return out
        if cm.group(1) == "setParameter":
            out.append((o, c))
        i = c + 1


def _variable_set_parameters(mask: str, var: str, start: int, end: int) -> list[tuple[int, int]]:
    """setParameter(...) calls on the query variable var between start and end (until it is assigned again)."""
    out = []
    for m in re.finditer(rf"(?<![\w$.]){re.escape(var)}(?![\w$])", mask[start:end]):
        at = start + m.end()
        if re.match(r"\s*=(?!=)", mask[at:]):
            break
        out += _chained_set_parameters(mask, at)
    return out


def _block_end(mask: str, i: int) -> int:
    depth = 0
    for j in range(i, len(mask)):
        if mask[j] == "{":
            depth += 1
        elif mask[j] == "}":
            depth -= 1
            if depth < 0:
                return j
    return len(mask)


def _fix_set_parameter_types(t: str, rel_path: str, model, consts: dict, named: dict, getters: dict,
                             hibernate: int) -> tuple[str, list[str]]:
    mask = java_code_mask(t)
    edits, changes, cache = [], [], {}
    for qm in re.finditer(r"\.\s*create(Named)?Query\s*\(", mask):
        o = qm.end() - 1
        c = _match_close(mask, o)
        if c == -1:
            continue
        span = t[o + 1:c]
        lits = _query_argument_literals(span)
        first = re.match(r"\s*(\w+)\s*(?:,|$)", mask[o + 1:c])
        if qm.group(1):
            query = named.get(lits[0][2]) if len(lits) == 1 else None
        elif lits:
            query = " ".join(x for _, _, x in lits)
        else:
            query = consts.get(first.group(1)) if first else None
        if not query:
            continue
        if query not in cache:
            cache[query] = _param_occurrences(query, model)
        occs = cache[query]
        calls = _chained_set_parameters(mask, c + 1)
        stmt_start = max(mask.rfind(";", 0, qm.start()), mask.rfind("{", 0, qm.start()), mask.rfind("}", 0, qm.start())) + 1
        am = re.match(r"\s*(?:(?:(?:private|protected|public|static|final|transient|volatile)\s+)*[\w$.]+(?:\s*<[^;{}()=]*>)?"
                      r"(?:\s*\[\s*\])*\s+)?(\w+)\s*=(?!=)", mask[stmt_start:qm.start()])
        if am:
            stmt_end = mask.find(";", c)
            if stmt_end != -1:
                calls += _variable_set_parameters(mask, am.group(1), stmt_end + 1, _block_end(mask, stmt_end + 1))
        for so, sc in calls:
            args = []
            depth, a = 0, so + 1
            for j in range(so + 1, sc + 1):
                ch = mask[j]
                if ch in "([{":
                    depth += 1
                elif ch in ")]}" and j < sc:
                    depth -= 1
                if (ch == "," and depth == 0) or j == sc:
                    args.append((a, j))
                    a = j + 1
            if len(args) != 2:
                continue
            key = t[args[0][0]:args[0][1]].strip()
            km = re.fullmatch(r'"(\w+)"|(\d+)', key)
            if not km or (km.group(1) or km.group(2)) not in occs:
                continue
            target = _param_target(occs[km.group(1) or km.group(2)])
            if not target:
                continue
            a0, a1 = args[1]
            expr = t[a0:a1]
            lead = len(expr) - len(expr.lstrip())
            typ, simple = _java_value_type(expr, mask[:a0], getters)
            arg = _param_arg_kind(typ, t)
            conv = _param_conversion(target[0], target[1], arg, hibernate, spel=False)
            if not conv:
                continue
            e = expr.strip()
            if re.fullmatch(r"-?\d+[lL]?", e):
                digits = e.rstrip("lL")
                rep = {"Long": digits + "L", "Integer": digits, "Short": f"(short) {digits}"}.get(
                    target[0], f"java.math.BigDecimal.valueOf({digits})")
            else:
                rep = _null_safe(conv, e, simple, arg in _PRIMITIVE_BOX, mask)
            edits.append((a0 + lead, a0 + lead + len(e), rep))
            changes.append(f"{rel_path}:{_line_of(t, so)}: setParameter({key}, {e}) - {arg} -> {target[0]}"
                           + (" list" if target[1] else "") + " for the attribute it is compared with")
    new = t
    for a, b, rep in sorted(set(edits), reverse=True):
        new = new[:a] + rep + new[b:]
    return new, changes


_SPECIAL_REPO_PARAMS = re.compile(r"(?:[\w.]+\.)?(?:Pageable|Sort|Limit|ScrollPosition|OffsetScrollPosition|KeysetScrollPosition|"
                                  r"Class)(?:<.*>)?$")
_DERIVED_OPS = sorted([(s, 0) for s in ("IsNotNull", "NotNull", "IsNull", "Null", "IsNotEmpty", "NotEmpty", "IsEmpty", "Empty",
                                        "IsTrue", "True", "IsFalse", "False", "Exists")]
                      + [(s, 2) for s in ("IsBetween", "Between")]
                      + [(s, 1) for s in ("IsLessThanEqual", "LessThanEqual", "IsLessThan", "LessThan", "IsGreaterThanEqual",
                                          "GreaterThanEqual", "IsGreaterThan", "GreaterThan", "IsBefore", "Before", "IsAfter",
                                          "After", "IsNotLike", "NotLike", "IsLike", "Like", "IsStartingWith", "StartingWith",
                                          "StartsWith", "IsEndingWith", "EndingWith", "EndsWith", "IsNotContaining",
                                          "NotContaining", "NotContains", "IsContaining", "Containing", "Contains", "IsNot",
                                          "Not", "Is", "Equals")]
                      + [(s, 3) for s in ("IsNotIn", "NotIn", "IsIn", "In")], key=lambda x: -len(x[0]))


def _repository_entity(mask: str) -> str | None:
    """Entity of a Spring Data repository interface (first type argument of the Repository it extends)."""
    m = re.search(r"\binterface\s+\w+(?:<[^{]*?>)?\s+extends\s+([^{]+)\{", mask)
    if not m:
        return None
    rm = re.search(r"\b\w*Repository\s*<\s*([\w.]+)\s*,", m.group(1))
    return rm.group(1).rsplit(".", 1)[-1] if rm else None


def _method_signature(t: str, mask: str, i: int):
    """The method declared at/after mask position i, skipping annotations: (start of its annotations, start of the
    return type, name, open paren, close paren, end (after ';'), params [(start, end, type, name, @Param name)])."""
    j = i
    ann_start = None
    while True:
        am = re.match(r"\s*@[\w.]+\s*", mask[j:])
        if not am:
            break
        ann_start = j + len(am.group(0)) - len(am.group(0).lstrip()) if ann_start is None else ann_start
        j += am.end()
        if mask[j:j + 1] == "(":
            c = _match_close(mask, j)
            if c < j:
                return None
            j = c + 1
    sm = re.match(r"(\s*)((?:public\s+|abstract\s+)*)(<[^>]*>\s*)?([\w.]+(?:\s*<.*?>)?(?:\[\])?)\s+(\w+)\s*\(", mask[j:], re.S)
    if not sm or sm.group(3) or "{" in sm.group(0):
        return None
    ret_start = j + sm.start(4) - (len(sm.group(2)) if sm.group(2) else 0)
    o = j + sm.end() - 1
    c = _match_close(mask, o)
    end = re.match(r"\s*(?:throws\s+[\w.,\s]+)?;", mask[c + 1:]) if c > o else None
    if not end:
        return None
    params, depth, a = [], 0, o + 1
    for k in range(o + 1, c + 1):
        ch = mask[k]
        if ch in "(<[{":
            depth += 1
        elif ch in ")>]}" and k < c:
            depth -= 1
        if (ch == "," and depth == 0) or k == c:
            raw = t[a:k]
            if raw.strip():
                pn = re.search(r"@(?:[\w.]+\.)?Param\s*\(\s*(?:value\s*=\s*)?\"(\w+)\"\s*\)", raw)
                body = re.sub(r"@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?|\bfinal\b", " ", raw).strip()
                pm = re.fullmatch(r"(.+?)\s*(\.\.\.)?\s+(\w+)", body, re.S)
                if not pm or pm.group(2):
                    return None
                params.append((a, k, " ".join(pm.group(1).split()), pm.group(3), pn.group(1) if pn else None))
            a = k + 1
    return (ann_start if ann_start is not None else j + len(sm.group(1)), ret_start, sm.group(5), o, c,
            c + 1 + end.end(), params)


def _derived_property_type(model, cls: str, prop: str):
    """Type of a derived query's property (OwnerName -> owner.name, Owner_Name), as Spring Data resolves it."""
    if "_" in prop:
        path, cur = prop.split("_"), cls
        ft = None
        for part in path:
            ft = model.field(cur, part[:1].lower() + part[1:]) if cur else None
            if not ft:
                return None
            cm = _COLLECTION_RX.match(ft[0])
            cur = (cm.group(1) if cm else ft[0]).rsplit(".", 1)[-1]
        return ft
    ft = model.field(cls, prop[:1].lower() + prop[1:])
    if ft:
        return ft
    for k in range(len(prop) - 1, 0, -1):
        if prop[k].isupper():
            head = model.field(cls, prop[:1].lower() + prop[1:k])
            if head:
                cm = _COLLECTION_RX.match(head[0])
                sub = _derived_property_type(model, (cm.group(1) if cm else head[0]).rsplit(".", 1)[-1], prop[k:])
                if sub:
                    return sub
    return None


def _derived_targets(model, entity: str, name: str) -> list | None:
    """For a derived query method name: per bindable parameter (attribute type, `in`), or None if it cannot be read."""
    m = re.fullmatch(r"(find|read|get|query|search|stream|count|exists|delete|remove)(\w*?)By([A-Z]\w*)", name)
    if not m:
        return None
    pred = re.split(r"OrderBy(?=[A-Z])", m.group(3), maxsplit=1)[0]
    out = []
    for part in re.split(r"(?:And|Or)(?=[A-Z])", pred):
        part = re.sub(r"(?:AllIgnoreCase|IgnoreCase|IgnoringCase)$", "", part)
        n, prop = 1, part
        for suffix, k in _DERIVED_OPS:
            if part.endswith(suffix) and len(part) > len(suffix):
                n, prop = k, part[:-len(suffix)]
                break
        ft = _derived_property_type(model, entity, prop)
        typ = None
        if ft and not _COLLECTION_RX.match(ft[0]):
            typ = re.sub(r"<.*", "", ft[0]).rsplit(".", 1)[-1]
            typ = _PRIMITIVE_BOX.get(typ, typ)
        if n == 3:
            out.append((typ, True))
        else:
            out += [(typ, False)] * n
    return out


def _derived_rename(name: str, taken: set) -> str | None:
    """Another name that derives the same query: findByX -> findAllByX, findAllByX -> readAllByX, ..."""
    m = re.fullmatch(r"(find|read|get|query|search|stream|count|exists|delete|remove)(\w*?)(By[A-Z]\w*)", name)
    if not m:
        return None
    verb, subject, rest = m.groups()
    cands = []
    if not subject:
        cands.append(f"{verb}All{rest}")
    alts = {"delete": ["remove"], "remove": ["delete"], "count": [], "exists": []}.get(verb, ["read", "query", "find", "get"])
    cands += [f"{v}{subject or 'All'}{rest}" for v in alts if v != verb]
    return next((c for c in cands if c not in taken), None)


def _fix_repository_parameter_types(t: str, rel_path: str, model, hibernate: int, impl_methods: set) -> tuple[str, list[str], list[str]]:
    """@Query methods: a value of another type is converted in the query (SpEL :#{...}, the method stays as it is).
    Derived query methods: the query method takes the attribute's type under a name that derives the same query, and
    the original method becomes a default method that converts and delegates (callers and mocks keep working)."""
    mask = java_code_mask(t)
    entity = _repository_entity(mask)
    if not entity or not re.search(r"\binterface\b", mask):
        return t, [], []
    edits, changes, todo = [], [], []
    taken = set(re.findall(r"\b(\w+)\s*\(", mask))
    handled = set()
    for qm in re.finditer(r"@(?:[\w.]+\.)?Query\s*\(", mask):
        o = qm.end() - 1
        c = _match_close(mask, o)
        if c < o:
            continue
        span = t[o + 1:c]
        sig = _method_signature(t, mask, qm.start())
        if not sig:
            continue
        handled.add(sig[1])
        if re.search(r"\bnativeQuery\s*=\s*true", span):
            continue
        params = sig[6]
        bindable = [p for p in params if not _SPECIAL_REPO_PARAMS.match(p[2])]
        attrs = [("value|query", _query_argument_literals(span))]
        cq = re.search(r"\bcountQuery\s*=\s*", span)
        if cq:
            rest = java_code_mask(span)[cq.end():]
            stop = next((k for k in range(len(rest)) if rest[k] == "," and rest[:k].count("(") == rest[:k].count(")")),
                        len(rest))
            attrs.append(("countQuery", [(cq.end() + a, cq.end() + b, x) for a, b, x in
                                         _query_argument_literals(span[cq.end():cq.end() + stop])]))
        n = 0
        for _, lits in attrs:
            query, offs = "", []
            for a, b, txt in lits:
                offs.append(len(query))
                query += txt + " "
            for key, occs in _param_occurrences(query, model).items():
                if key.isdigit():
                    idx = int(key) - 1
                    p = bindable[idx] if 0 <= idx < len(bindable) else None
                    ref = f"[{params.index(p)}]" if p else None
                    if p and params.index(p) != idx:
                        continue
                else:
                    p = next((x for x in params if (x[4] or x[3]) == key), None)
                    ref = f"#{key}" if p else None
                if not p:
                    continue
                arg = _param_arg_kind(p[2], t)
                for s0, s1, typ, is_in, neutral in occs:
                    conv = _param_conversion(typ, is_in, arg, hibernate, spel=True) if typ and not neutral else None
                    if not conv:
                        continue
                    for (a, b, txt), off in zip(lits, offs):
                        if off <= s0 and s1 <= off + len(txt):
                            f0 = o + 1 + a + (s0 - off)
                            edits.append((f0, f0 + (s1 - s0), ("?" if key.isdigit() else ":") + "#{" + conv.replace("{x}", ref) + "}"))
                            n += 1
                            break
        if n:
            changes.append(f"{rel_path}:{_line_of(t, qm.start())}: @Query of {sig[2]}(): {n} parameter(s) converted to the "
                           f"attribute's type in the query (SpEL)")
    for mm in re.finditer(r"(?m)^[ \t]*(?:@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*)*(?:public\s+|abstract\s+)?[\w.]+(?:\s*<[^;{}()]*?>)?(?:\[\])?\s+"
                          r"((?:find|read|get|query|search|stream|count|exists|delete|remove)\w*?By[A-Z]\w*)\s*\(", mask):
        sig = _method_signature(t, mask, mm.start() + len(mm.group(0)) - len(mm.group(0).lstrip()))
        if not sig or sig[1] in handled or sig[2] in impl_methods:
            continue
        params = sig[6]
        bindable = [p for p in params if not _SPECIAL_REPO_PARAMS.match(p[2])]
        targets = _derived_targets(model, entity, sig[2])
        if targets is None or len(targets) != len(bindable):
            continue
        convs = []
        for p, (typ, is_in) in zip(bindable, targets):
            arg = _param_arg_kind(p[2], t)
            conv = _param_conversion(typ, is_in, arg, hibernate, spel=False) if typ else None
            convs.append((p, typ, is_in, arg, conv))
        if not any(cv[4] for cv in convs):
            continue
        new_name = _derived_rename(sig[2], taken)
        if not new_name:
            todo.append(f"{rel_path}:{_line_of(t, sig[1])}: {sig[2]}() passes " + ", ".join(
                f"{cv[3]} for {cv[1]}" for cv in convs if cv[4]) + " - Hibernate rejects that type (OpenJPA converted it); "
                "give the parameter the attribute's type")
            continue
        taken.add(new_name)
        line_start = t.rfind("\n", 0, sig[0]) + 1
        indent = re.match(r"[ \t]*", t[line_start:]).group(0)
        decl = t[sig[1]:sig[5]].strip()
        ret = t[sig[1]:t.find(sig[2], sig[1])].strip()
        new_params, call_args, imports = [], [], set()
        for p in params:
            cv = next((x for x in convs if x[0] is p), None)
            ptype = p[2]
            if cv and cv[4]:
                if cv[2]:
                    ptype = re.sub(r"<\s*[\w.]+\s*>", f"<{cv[1]}>", ptype)
                else:
                    ptype = cv[1]
                if cv[1] in ("LocalDate", "LocalDateTime", "LocalTime"):
                    imports.add(f"java.time.{cv[1]}")
                elif cv[1] == "BigDecimal":
                    imports.add("java.math.BigDecimal")
                call_args.append(_null_safe(cv[4], p[3], True, cv[3] in _PRIMITIVE_BOX, mask))
            else:
                call_args.append(p[3])
            new_params.append(f"{ptype} {p[3]}")
        anns = t[sig[0]:sig[1]]
        keep = "".join(a for a in re.findall(r"@(?:[\w.]+\.)?(?:Override|Deprecated)\b\s*", anns))
        moved = re.sub(r"@(?:[\w.]+\.)?(?:Override|Deprecated)\b\s*", "", anns)
        body = f"{'' if ret == 'void' else 'return '}{new_name}({', '.join(call_args)});"
        text = (f"{keep}default {decl[:-1].rstrip()} {{\n{indent}    {body}\n{indent}}}\n\n"
                f"{indent}{moved}{ret} {new_name}({', '.join(new_params)});")
        edits.append((sig[0], sig[5], text))
        edits.append((-1, -1, "|".join(sorted(imports))))
        changes.append(f"{rel_path}:{_line_of(t, sig[1])}: derived query {sig[2]}({', '.join(p[2] for p in params)}) -> "
                       f"{new_name}({', '.join(x.rsplit(' ', 1)[0] for x in new_params)}); {sig[2]}() stays as a default "
                       f"method that converts the values")
    imports = set()
    for a, b, rep in edits:
        if a == -1 and rep:
            imports.update(rep.split("|"))
    new = t
    for a, b, rep in sorted((e for e in edits if e[0] != -1), reverse=True):
        new = new[:a] + rep + new[b:]
    for imp in sorted(imports):
        new = add_import(new, imp)
    return new, changes, todo


def fix_query_parameter_types(root: Path, hibernate: int) -> tuple[list[str], list[str]]:
    """Query parameters bound with another type than the attribute they are compared with: OpenJPA converted the value
    (java.util.Date / Calendar / Timestamp -> LocalDate cut to the day, Date -> LocalDateTime, Time -> LocalTime,
    LocalDateTime -> LocalDate; Integer <-> Long <-> Short <-> BigDecimal), Hibernate rejects it ('did not match expected
    type' - numbers only on 5.6). Converted where the value's declared type and the attribute are known:
    setParameter(...) on createQuery / createNamedQuery / a query variable, @Query methods (in the query, SpEL) and
    derived query methods (a default method converts and delegates). Verified on OpenJPA 3.2 and Hibernate
    5.6/6.6/7.4."""
    changes, todo = [], []
    model = named = getters = None
    impl_methods = None
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"\bsetParameter\s*\(|@(?:[\w.]+\.)?Query\b|\binterface\s+\w+[^{]*Repository\s*<", t):
            continue
        if model is None:
            model, named, getters = EntityModel(root), _named_queries(root), _getter_types(root)
            impl_methods = set()
            for q in java_sources(root):
                if q.stem.endswith("Impl"):
                    impl_methods.update(re.findall(r"\bpublic\s+(?:(?:static|final|abstract|synchronized|default|native|strictfp)\s+)*"
                                       r"(?:<[^;{}()]*>\s*)?[\w$.]+(?:\s*<[^;{}()=]*>)?(?:\s*\[\s*\])*\s+(\w+)\s*\(",
                                       java_code_mask(read(q) or "")))
        if not model.entity:
            return changes, todo
        r = rel(p, root)
        new, ch = _fix_set_parameter_types(t, r, model, _string_constants(t), named, getters, hibernate)
        new, ch2, td = _fix_repository_parameter_types(new, r, model, hibernate, impl_methods)
        if write_if_changed(p, t, new):
            changes += ch + ch2
        todo += td
    return ([c + " - Hibernate rejects a value of another type ('did not match expected type'), OpenJPA converted it"
             for c in changes], todo)


# --- behaviour OpenJPA has and Hibernate does not (checked with the same probe on OpenJPA 3.2 and Hibernate 5.6/6.6/7.4) ---

def _class_members(mask: str, name: str) -> tuple[int, int, list[tuple[int, int]]] | None:
    """(body start, body end, [(start, end) of its fields and method headers]) of a class of a masked source."""
    cm = re.search(rf"\bclass\s+{re.escape(name)}\b[^{{;]*\{{", mask)
    if not cm:
        return None
    end = _block_end(mask, cm.end())
    members, a, braces, parens = [], cm.end(), 0, 0
    for i in range(cm.end(), end):
        ch = mask[i]
        if ch in "()":
            parens += 1 if ch == "(" else -1
        elif parens:
            continue                                  # braces of annotation arguments
        elif ch == "{":
            if braces == 0:
                members.append((a, i))
            braces += 1
        elif ch == "}":
            braces -= 1
            if braces == 0:
                a = i + 1
        elif ch == ";" and braces == 0:
            if i > a:
                members.append((a, i))
            a = i + 1
    return cm.end(), end, members


def _member_head(member: str) -> tuple[str, str]:
    """(annotations, declaration) of a masked class member."""
    i = 0
    while True:
        am = re.match(r"\s*@[\w.]+\s*", member[i:])
        if not am:
            return member[:i], member[i:].strip()
        i += am.end()
        if member[i:i + 1] == "(":
            c = _match_close(member, i)
            if c < i:
                return member, ""
            i = c + 1


_FIELD_DECL_RX = re.compile(r"((?:(?:private|protected|public|static|final|transient|volatile)\s+)*)([\w.]+(?:\s*<[^=]*>)?(?:\s*\[\s*\])*)\s+(\w+)\s*(=.*)?",
                            re.S)


def _embeddable_facts(root: Path) -> dict[str, dict]:
    """@Embeddable class -> fields {name: type}, problem (why an empty instance cannot stand for all-null columns or
    None), ctor ('public' / 'package' / None) and accessors (names with a getter and a setter)."""
    out: dict[str, dict] = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if "Embeddable" not in t:
            continue
        mask = java_code_mask(t)
        for head, name, _ in _annotated_classes(mask):
            if not re.search(r"@(?:[\w.]+\.)?Embeddable\b", head):
                continue
            body = _class_members(mask, name)
            if not body:
                continue
            fields, problem, ctors, methods = {}, None, [], set()
            for a, b in body[2]:
                ann, decl = _member_head(mask[a:b])
                cm = re.match(rf"((?:public|protected|private)\s+)?{re.escape(name)}\s*\(\s*(\)?)", decl)
                if cm:
                    empty = bool(cm.group(2)) and not re.sub(r"\bsuper\s*\(\s*\)\s*;", "", mask[b + 1:_block_end(mask, b + 1)]).strip()
                    if cm.group(2) and not empty:
                        problem = problem or "its constructor sets values"
                    ctors.append((bool(cm.group(2)), (cm.group(1) or "package").strip()))
                    continue
                mm = re.search(r"\b(\w+)\s*\(", re.sub(r"=.*", "", decl, flags=re.S))
                if mm:
                    methods.add(mm.group(1))
                    continue
                fm = _FIELD_DECL_RX.fullmatch(decl)
                if not fm or re.search(r"\b(?:static|transient)\b", fm.group(1)) or re.search(r"@(?:[\w.]+\.)?Transient\b", ann):
                    continue
                fields[fm.group(3)] = fm.group(2)
                if fm.group(2) in _PRIMITIVE_BOX:
                    problem = problem or f"its attribute {fm.group(3)} is a primitive ({fm.group(2)})"
                elif fm.group(4) and re.sub(r"\s", "", fm.group(4)) != "=null":
                    problem = problem or f"its attribute {fm.group(3)} has an initial value"
            ctor = next((v for no_arg, v in ctors if no_arg), None if ctors else "public")
            lm = re.search(r"@(?:lombok\.)?NoArgsConstructor\b(\s*\([^)]*\))?", head)
            if lm:
                am = re.search(r"AccessLevel\.(\w+)", lm.group(1) or "")
                ctor = {"PROTECTED": "protected", "PRIVATE": "private", "PACKAGE": "package"}.get(am.group(1) if am else "", "public")
            elif re.search(r"@(?:lombok\.)?AllArgsConstructor\b|@(?:lombok\.)?RequiredArgsConstructor\b", head) and not ctors:
                ctor = None
            if re.search(r"\babstract\b", head) or not re.search(r"\bpublic\b", head) and ctor == "public":
                ctor = None if "abstract" in head else "package"
            lombok = bool(re.search(r"@(?:lombok\.)?Data\b", head)
                          or re.search(r"@(?:lombok\.)?Getter\b", head) and re.search(r"@(?:lombok\.)?Setter\b", head))
            pm = re.search(r"(?m)^\s*package\s+([\w.]+)\s*;", mask)
            ext = re.search(rf"\bclass\s+{re.escape(name)}\s+extends\s+([\w.]+)", mask)
            out[name] = {"fields": fields, "problem": problem, "ctor": ctor, "package": pm.group(1) if pm else "",
                         "parent": ext.group(1).rsplit(".", 1)[-1] if ext else None,
                         "access": {f for f in fields if lombok or {"get" + f[0].upper() + f[1:], "set" + f[0].upper() + f[1:]} <= methods}}
    return out


def fix_null_embeddeds(root: Path) -> tuple[list[str], list[str]]:
    """An @Embedded attribute whose columns are all null: OpenJPA loads an empty object, Hibernate null - entity.getX().getY()
    ends in a NullPointerException. The entity creates the empty object after loading (@PostLoad); Hibernate treats null and
    an empty embeddable as the same value, so nothing is written and the version stays. (Hibernate 5/6 had a setting for it,
    Hibernate 7 has none.)"""
    changes, todo = [], []
    embeddables = None
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass)\b", t):
            continue
        if embeddables is None:
            embeddables = _embeddable_facts(root)
        if not embeddables:
            return [], []
        mask = java_code_mask(t)
        pm = re.search(r"(?m)^\s*package\s+([\w.]+)\s*;", mask)
        pkg, edits = pm.group(1) if pm else "", []
        for head, name, _ in _annotated_classes(mask):
            if not re.search(r"@(?:[\w.]+\.)?(?:Entity|MappedSuperclass)\b", head):
                continue
            body = _class_members(mask, name)
            if not body or f"initEmbeddedOf{name}(" in t:
                continue
            lines, post, last_field = [], None, None
            for a, b in body[2]:
                ann, decl = _member_head(mask[a:b])
                if re.search(r"@(?:[\w.]+\.)?PostLoad\b", ann):
                    post = b + 1 if mask[b] == "{" else None
                fm = _FIELD_DECL_RX.fullmatch(decl)
                if not fm or re.search(r"\b(?:static|transient|final)\b", fm.group(1)) \
                        or re.search(r"@(?:[\w.]+\.)?(?:EmbeddedId|Transient|Id|Convert|ElementCollection)\b", ann):
                    continue
                typ, var = fm.group(2), fm.group(3)
                fact = embeddables.get(typ.rsplit(".", 1)[-1])
                if not fact:
                    continue
                problem = fact["problem"] or (embeddables.get(fact["parent"]) or {}).get("problem")
                if not problem and not (fact["ctor"] == "public" or fact["ctor"] in ("package", "protected") and fact["package"] == pkg):
                    problem = "its no-argument constructor is not accessible from the entity"
                where = f"{rel(p, root)}:{t.count(chr(10), 0, a + len(mask[a:b]) - len(mask[a:b].lstrip())) + 1}"
                if problem:
                    todo.append(f"{where}: {name}.{var} is null after loading when all columns of {typ} are null (OpenJPA: an empty "
                                f"object) - {problem}, so an empty object would be written back: handle null where {var} is used"
                                + (" (Hibernate 5.6 does not even save the entity while it is null)" if "primitive" in problem else ""))
                    continue
                lines.append((var, f"if ({var} == null) {{", f"{var} = new {typ}();"))
                for f, ft in fact["fields"].items():
                    inner = embeddables.get(ft.rsplit(".", 1)[-1])
                    if not inner:
                        continue
                    cap = f[0].upper() + f[1:]
                    if (inner["problem"] or f not in fact["access"] or inner["package"] != pkg or fact["package"] != pkg
                            or inner["ctor"] in (None, "private") or any(x.rsplit(".", 1)[-1] in embeddables for x in inner["fields"].values())):
                        todo.append(f"{where}: {name}.{var}.{f} is null after loading when all its columns are null (OpenJPA: an "
                                    f"empty object) - handle null where it is used")
                        continue
                    lines.append((f"{var}.{f}", f"if ({var}.get{cap}() == null) {{", f"{var}.set{cap}(new {ft}());"))
            if post:                                  # an earlier run already put them into the class's own @PostLoad method
                own = t[post:_block_end(mask, post)]
                lines = [x for x in lines if x[1] not in own]
            if not lines:
                continue
            first = next((re.match(r"[ \t]*", ln).group(0) for ln in t[body[0]:body[1]].split("\n")[1:] if ln.strip()), "    ")
            unit = "\t" if "\t" in first else "    "
            ind = first or unit
            code = "".join(f"{ind}{unit}{cond}\n{ind}{unit}{unit}{stmt}\n{ind}{unit}}}\n" for _, cond, stmt in lines)
            if post:
                edits.append((post, post, "\n" + code.rstrip("\n")))
            else:
                end = body[1]
                ls = t.rfind("\n", 0, end) + 1
                at = ls if not t[ls:end].strip() else end
                lead = "" if t[:at].endswith("\n") else "\n"
                edits.append((at, at, f"{lead}\n{ind}/** Embedded objects are never null after loading, also when all their columns are null. */\n"
                                      f"{ind}@PostLoad\n{ind}private void initEmbeddedOf{name}() {{\n{code}{ind}}}\n"))
            changes.append(f"{rel(p, root)}: {name}: {', '.join(v for v, _, _ in lines)} "
                           f"{'are' if len(lines) > 1 else 'is'} never null after loading (@PostLoad) - Hibernate loads null when all "
                           f"columns of an embedded object are null, OpenJPA an empty object")
        if edits:
            new = _apply_edits(t, edits)
            if "@PostLoad" in new:
                new = add_import(new, persistence_pkg(new) + ".PostLoad")
            write_file(p, new)
    return changes, todo


def _version_attributes(root: Path, model: "EntityModel") -> dict[str, tuple[str, str]]:
    """class simple name -> (name, type) of the @Version attribute it declares."""
    out = {}
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if not re.search(r"@(?:[\w.]+\.)?Version\b", t):
            continue
        mask = java_code_mask(t)
        for _, name, _ in _annotated_classes(mask):
            body = _class_members(mask, name)
            for a, b in body[2] if body else ():
                ann, decl = _member_head(mask[a:b])
                if not re.search(r"@(?:[\w.]+\.)?Version\b", ann):
                    continue
                fm = _FIELD_DECL_RX.fullmatch(decl)
                gm = re.search(r"([\w.]+)\s+(?:get|is)([A-Z]\w*)\s*\(\s*\)", decl)
                if fm:
                    out[name] = (fm.group(3), fm.group(2))
                elif gm:
                    out[name] = (gm.group(2)[0].lower() + gm.group(2)[1:], gm.group(1))
    return out


def fix_bulk_update_versions(root: Path) -> tuple[list[str], list[str]]:
    """A bulk JPQL update increments the @Version of the rows in OpenJPA, not in Hibernate: a user who loaded a row before
    would overwrite the bulk change unnoticed. The update increments it itself (plain JPQL, the same on every provider)."""
    changes, todo = [], []
    model = versions = None
    for p in java_sources(root):
        t = read(p) or ""
        if not re.search(r"\"\s*update\s", t, re.I):
            continue
        if model is None:
            model = EntityModel(root)
            versions = _version_attributes(root, model)
        if not versions:
            return changes, todo
        edits = []
        for s in _jpql_sites(t, {}):
            q = _mask_jpql_strings(s["query"])
            m = re.match(r"\s*update\s+([\w.]+)(?:\s+(?:as\s+)?(?!set\b)(\w+))?\s+set\b", q, re.I)
            cls = model.entity.get(m.group(1).rsplit(".", 1)[-1]) if m else None
            seen = set()
            while cls and cls not in versions and cls not in seen:
                seen.add(cls)
                cls = model.parent.get(cls)
            if not cls or cls not in versions:
                continue
            attr, typ = versions[cls]
            depth, end = 0, len(q.rstrip())
            for tok in re.finditer(r"[()]|\bwhere\b", q[m.end():], re.I):
                if tok.group(0) in "()":
                    depth += 1 if tok.group(0) == "(" else -1
                elif depth == 0:
                    end = m.end() + tok.start()
                    break
            if re.search(rf"(?<!\w){re.escape(attr)}\s*=", q[m.end():end]):
                continue
            where = f"{rel(p, root)}:{s['line']}"
            if typ.rsplit(".", 1)[-1] not in ("int", "long", "short", "Integer", "Long", "Short"):
                todo.append(f"{where}: this bulk update leaves the @Version {attr} ({typ}) unchanged on Hibernate, OpenJPA updated it - "
                            f"set it in the query")
                continue
            at = len(q[:end].rstrip())
            path = f"{m.group(2)}.{attr}" if m.group(2) else attr
            fe = _site_edits(s, [(at, at, f", {path} = {path} + 1")])
            if fe is None:
                todo.append(f"{where}: bulk update without a version increment - add `{path} = {path} + 1` to its set clause")
                continue
            edits += fe
            changes.append(f"{where}: bulk update also sets {path} = {path} + 1 - OpenJPA increments the @Version in bulk updates, "
                           f"Hibernate does not")
        if edits:
            write_file(p, _apply_edits(t, sorted(set(edits))))
    return changes, todo


_HQL_CAST = {"Long": "long", "Integer": "integer", "Short": "short", "String": "string", "BigDecimal": "big_decimal",
             "Double": "double", "LocalDate": "LocalDate", "LocalDateTime": "LocalDateTime", "Date": "timestamp", "Timestamp": "timestamp"}


def _null_arguments(root: Path) -> set[tuple[str, int, int]]:
    """(method name, number of arguments, index) of the arguments passed as a literal null in the main sources."""
    out = set()
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        if "null" not in t:
            continue
        mask = java_code_mask(t)
        for m in re.finditer(r"(?<=[(,\s])null(?=\s*[,)])", mask):
            o = _open_paren_around(mask, m.start(), annotation=False)
            nm = re.search(r"\.\s*(\w+)\s*$", mask[max(0, o - 200):o]) if o else None
            c = _match_close(mask, o) if nm else -1
            if c <= m.start():
                continue
            args = split_top_level(t[o + 1:c])
            for i, a in enumerate(args):
                if a.strip() == "null":
                    out.add((nm.group(1), len(args), i))
    return out


def _java_params(t: str, a: int, b: int) -> list[tuple[str, str]]:
    """(annotations, name) of the parameters in t[a:b]."""
    out = []
    for raw in split_top_level(t[a:b]):
        m = re.search(r"(\w+)\s*$", raw)
        if m:
            out.append((raw[:m.start()], m.group(1)))
    return out


def fix_null_query_parameters(root: Path) -> tuple[list[str], list[str]]:
    """`x.a = :p` with p = null: OpenJPA compares with IS NULL (`<>`: IS NOT NULL), in Hibernate the comparison is never
    true and the rows are missing. Rewritten where null really arrives: setParameter(.., null), a @Nullable parameter, a
    method called with a literal null. The parameter is cast because DB2 rejects an untyped `? is null` (SQLCODE -418)."""
    if not any(re.search(r"@(?:[\w.]+\.)?(?:Query|NamedQuery)\b|\.\s*create(?:Named)?Query\b", read(p) or "")
               for p in java_sources(root, main_only=True)):
        return [], []
    changes, todo = [], []
    model, named, nulls = EntityModel(root), _named_queries(root), _null_arguments(root)
    norm = lambda q: " ".join(q.split())
    wanted: dict[str, set] = {}                       # normalized query -> parameters that can be null
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        mask = java_code_mask(t)
        for m in re.finditer(r"@(?:[\w.]+\.)?Query\s*\(", mask):
            sig = _method_signature(t, mask, m.start())
            if not sig:
                continue
            c = _match_close(mask, m.end() - 1)
            query = " ".join(x for _, _, x in _query_argument_literals(t[m.end():c]))
            params, pos = sig[6], 0
            for i, (a, b, typ, pname, param_name) in enumerate(params):
                if _SPECIAL_REPO_PARAMS.match(typ):
                    continue
                pos += 1
                if "@Nullable" in mask[a:b] or (sig[2], len(params), i) in nulls:
                    wanted.setdefault(norm(query), set()).update({param_name or pname, str(pos)})
        consts = None
        for m in re.finditer(r"\.\s*create(Named)?Query\s*\(", mask):
            c = _match_close(mask, m.end() - 1)
            if c == -1:
                continue
            lits = _query_argument_literals(t[m.end():c])
            first = re.match(r"\s*(\w+)\s*(?:,|$)", mask[m.end():c])
            consts = consts if consts is not None else _string_constants(t)
            query = named.get(lits[0][2]) if m.group(1) and len(lits) == 1 else " ".join(x for _, _, x in lits) if lits \
                else consts.get(first.group(1)) if first else None
            if not query:
                continue
            calls = _chained_set_parameters(mask, c + 1)
            start = max(mask.rfind(ch, 0, m.start()) for ch in ";{}") + 1
            am = re.match(r"\s*(?:[\w$.]+(?:\s*<[^;{}()=]*>)?\s+)?(\w+)\s*=(?!=)", mask[start:m.start()])
            semi = mask.find(";", c)
            if am and semi != -1:
                calls += _variable_set_parameters(mask, am.group(1), semi + 1, _block_end(mask, semi + 1))
            nullable = None
            for so, sc in calls:
                args = split_top_level(t[so + 1:sc])
                km = re.fullmatch(r'"(\w+)"|(\d+)', args[0].strip()) if len(args) == 2 else None
                if not km:
                    continue
                value = args[1].strip()
                if nullable is None:                  # the parameters of the enclosing method that can be null
                    nullable = set()
                    head = None
                    for hm in re.finditer(r"\b(\w+)\s*\(([^(){};]*(?:\([^(){};]*\)[^(){};]*)*)\)\s*(?:throws\s+[\w.,\s]+)?\{",
                                          mask[max(0, m.start() - 20000):m.start()]):
                        if hm.group(1) not in ("if", "for", "while", "switch", "catch", "synchronized", "try"):
                            head = hm
                    if head:
                        off = max(0, m.start() - 20000)
                        ps = _java_params(mask, off + head.start(2), off + head.end(2))
                        nullable = {n for i, (ann, n) in enumerate(ps) if "@Nullable" in ann or (head.group(1), len(ps), i) in nulls}
                if value == "null" or value in nullable:
                    wanted.setdefault(norm(query), set()).add(km.group(1) or km.group(2))
    if not wanted:
        return changes, todo
    for p in java_sources(root, main_only=True):
        t = read(p) or ""
        edits = []
        sites = _jpql_sites(t, {}) if re.search(r"Query|static\s+final\s+String", t) else []
        by_method = {s["ann"]: wanted.get(norm(s["query"])) for s in sites if s["kind"] == "repository"}
        for s in sites:
            keys = wanted.get(norm(s["query"]))
            if s["kind"] == "count":                  # the countQuery of a method: the same parameters
                keys = by_method.get(s["ann"]) or keys
            if not keys:
                continue
            q = _mask_jpql_strings(s["query"])
            cond = re.search(r"\bwhere\b", q, re.I)
            for key, occs in _param_occurrences(s["query"], model).items():
                if key not in keys or any(o[4] for o in occs) or not cond:
                    continue
                for a, b, typ, is_in, _ in occs:
                    pm = re.search(_JPQL_PATH + r"\s*(=|<>|!=)\s*$", q[:a])
                    if a < cond.end() or not pm or is_in:
                        continue
                    where, ref = f"{rel(p, root)}:{s['line']}", q[a:b]
                    text = " ".join(q[pm.start(1):b].split())
                    if typ not in _HQL_CAST:
                        todo.append(f"{where}: `{text}` can get null: OpenJPA then compares with IS NULL, Hibernate finds nothing - use "
                                    f"a query with `is null` for that case")
                        continue
                    test = "is null" if pm.group(2) == "=" else "is not null"
                    fe = _site_edits(s, [(pm.start(1), pm.start(1), "("),
                                         (b, b, f" or {pm.group(1)} {test} and cast({ref} as {_HQL_CAST[typ]}) is null)")])
                    if fe is None:
                        todo.append(f"{where}: `{text}` can get null: OpenJPA then compares with IS NULL, Hibernate finds nothing")
                        continue
                    edits += fe
                    changes.append(f"{where}: `{text}` also matches when the parameter is null ({test}), as in OpenJPA - in Hibernate "
                                   f"a comparison with null is never true")
        if edits:
            write_file(p, _apply_edits(t, sorted(set(edits))))
    return changes, sorted(set(todo))


_STRING_JDBC = {"CHAR_AS_STRING": "CharJdbcType", "VARCHAR_AS_STRING": "VarcharJdbcType"}
_GENERATED_RESOLVE = "resolveSqlTypeDescriptor(String columnTypeName, int jdbcTypeCode, int precision, int scale,"


def _string_jdbc_constant(name: str, base: str, i1: str) -> str:
    i2 = i1 + ("\t" if i1.startswith("\t") else "    ")
    i3 = i2 + ("\t" if i1.startswith("\t") else "    ")
    return (f"{i1}/** Read as String also for length 1 - Hibernate 6 reads CHAR(1)/VARCHAR(1) as Character ('' becomes ' ' or null). */\n"
            f"{i1}private static final JdbcType {name} = new {base}() {{\n"
            f"{i2}// Hibernate 6.x\n{i2}@SuppressWarnings(\"unchecked\")\n"
            f"{i2}public <T> JavaType<T> getJdbcRecommendedJavaTypeMapping(Integer length, Integer scale, TypeConfiguration typeConfiguration) {{\n"
            f"{i3}return (JavaType<T>) typeConfiguration.getJavaTypeRegistry().getDescriptor(String.class);\n{i2}}}\n\n"
            f"{i2}// Hibernate 7.x\n"
            f"{i2}public JavaType<?> getRecommendedJavaType(Integer length, Integer scale, TypeConfiguration typeConfiguration) {{\n"
            f"{i3}return typeConfiguration.getJavaTypeRegistry().getDescriptor(String.class);\n{i2}}}\n"
            f"{i1}}};\n\n")


def _ensure_string_jdbc_types(text: str) -> str:
    """In a converted dialect's resolveSqlTypeDescriptor: Hibernate 5 type mappings to STRING must really yield a String.
    Hibernate 6 derives the Java type from the JDBC type and the length - CHAR(1) and VARCHAR(1) become Character, and
    an empty string turns into ' ' or null. Also restores Hibernate 5's VARCHAR(1) -> String for native query results."""
    if _GENERATED_RESOLVE not in text:
        return text
    def per_code(m):
        const = "CHAR_AS_STRING" if m.group(2) in ("CHAR", "NCHAR") else "VARCHAR_AS_STRING"
        return m.group(1) + f"return {const};"
    new = re.sub(r"(if \(jdbcTypeCode == Types\.(\w+)[^\n]*\{\s*\n\s*)return jdbcTypeRegistry\.getDescriptor\(Types\.VARCHAR\);", per_code, text)
    mm = re.search(r"JdbcTypeRegistry jdbcTypeRegistry\) \{[ \t]*\n", new)
    if mm and not re.search(r"jdbcTypeCode == Types\.VARCHAR \|\| jdbcTypeCode == Types\.NVARCHAR", new):
        ind = re.match(r"[ \t]*", new[mm.end():]).group(0) or "        "
        i3 = ind + ("\t" if ind.startswith("\t") else "    ")
        rule = (f"{ind}// Hibernate 5 read VARCHAR(1) as String; Hibernate 6 reads it as Character\n"
                f"{ind}if ((jdbcTypeCode == Types.VARCHAR || jdbcTypeCode == Types.NVARCHAR) && precision <= 1) {{\n"
                f"{i3}return VARCHAR_AS_STRING;\n{ind}}}\n")
        new = new[:mm.end()] + rule + new[mm.end():]
    cm = re.search(r"\bclass\s+\w+[^{]*\{[ \t]*\n", new)
    if cm:
        nxt = re.search(r"\n([ \t]+)\S", new[cm.end() - 1:])
        i1 = nxt.group(1) if nxt else "    "
        add = "".join(_string_jdbc_constant(n, b, i1) for n, b in _STRING_JDBC.items()
                      if re.search(rf"return {n};", new) and not re.search(rf"JdbcType {n}\s*=", new))
        if add:
            new = new[:cm.end()] + "\n" + add + new[cm.end():].lstrip("\n")
            for imp in ("org.hibernate.type.descriptor.java.JavaType", "org.hibernate.type.descriptor.jdbc.CharJdbcType",
                        "org.hibernate.type.descriptor.jdbc.VarcharJdbcType", "org.hibernate.type.spi.TypeConfiguration"):
                if imp.rsplit(".", 1)[1] in new.replace(f"import {imp};", ""):
                    new = add_import(new, imp)
    return new


def fix_custom_dialects(root: Path, db2_platform: str | None = None) -> tuple[list[str], list[str]]:
    """Own Dialect subclasses (e.g. `CustomDb2390Dialect extends DB2390Dialect`) on Hibernate 6/7: the removed
    version-specific base dialect -> its Hibernate 6 class, registerHibernateType(...) -> a resolveSqlTypeDescriptor
    override, supportsSequences() -> getSequenceSupport(). Also plain references to removed dialect classes."""
    changes, todo = [], []
    for p in java_sources(root):
        t = read(p) or ""
        if "org.hibernate.dialect" not in t and "registerHibernateType" not in t:
            continue
        new, notes = t, []
        # 1. removed dialect classes (imports, FQNs, then simple names when the import was swapped)
        for m in sorted(set(re.findall(r"\borg\.hibernate\.dialect\.(\w+Dialect)\b", new))):
            repl = h6_dialect(m, db2_platform)
            if not repl:
                continue
            simple_imported = re.search(rf"^\s*import\s+org\.hibernate\.dialect\.{m}\s*;", new, re.M) is not None
            new = re.sub(rf"\borg\.hibernate\.dialect\.{m}\b", f"org.hibernate.dialect.{repl}", new)
            if simple_imported:
                body_start = new.find(f"import org.hibernate.dialect.{repl};")
                head, tail = new[:body_start], new[body_start:]
                tail = re.sub(rf"(?<![\w.]){m}\b", repl, tail)
                new = head + tail
                # the same import twice (the class already imported the new name too)
                imp = f"import org.hibernate.dialect.{repl};\n"
                while new.count(imp) > 1:
                    i = new.rfind(imp)
                    new = new[:i] + new[i + len(imp):]
            notes.append(f"{m} -> {repl}")
        cls = re.search(r"\bclass\s+(\w+)\s+extends\s+([\w.]+Dialect)\b", new)
        if cls:
            name, base = cls.group(1), cls.group(2).rsplit(".", 1)[-1]
            # 2. registerHibernateType -> resolveSqlTypeDescriptor
            rules = []
            for rm in list(_REGISTER_TYPE_RX.finditer(new)):
                basic = (rm.group("basic") or rm.group("name") or "").upper()
                jdbc = _BASIC_TO_JDBC.get(basic)
                if not jdbc:
                    continue
                rules.append((rm.group("comments"), rm.group("code"), rm.group("len"), jdbc))
            if rules and "resolveSqlTypeDescriptor" not in new:
                new = _REGISTER_TYPE_RX.sub(lambda rm: "" if _BASIC_TO_JDBC.get((rm.group("basic") or rm.group("name") or "").upper())
                                            else rm.group(0), new)
                ind = re.search(rf"^([ \t]*)(?:public|protected|private)?\s*{name}\s*\(", new, re.M)
                i1 = ind.group(1) if ind else "    "
                i2 = i1 + ("\t" if i1.startswith("\t") else "    ")
                i3 = i2 + ("\t" if i1.startswith("\t") else "    ")
                rules.sort(key=lambda r: r[2] is None)  # length-specific rules first, like Hibernate 5's TypeNames
                body = []
                for comments, code, length, jdbc in rules:
                    for c in comments.splitlines():
                        body.append(i2 + c.strip())
                    cond = f"jdbcTypeCode == Types.{code}" + (f" && precision <= {length}" if length else "")
                    body += [f"{i2}if ({cond}) {{", f"{i3}return jdbcTypeRegistry.getDescriptor(Types.{jdbc});", f"{i2}}}"]
                method = (f"\n{i1}@Override\n{i1}public JdbcType resolveSqlTypeDescriptor(String columnTypeName, int jdbcTypeCode, "
                          f"int precision, int scale,\n{i1}        JdbcTypeRegistry jdbcTypeRegistry) {{\n" + "\n".join(body) +
                          f"\n{i2}return super.resolveSqlTypeDescriptor(columnTypeName, jdbcTypeCode, precision, scale, jdbcTypeRegistry);\n"
                          f"{i1}}}\n")
                end = _class_end(new)
                new = new[:end].rstrip() + "\n" + method + new[end:]
                # a constructor that only registered types is now empty
                new = re.sub(rf"\n(?:[ \t]*\n)*[ \t]*public\s+{name}\s*\(\s*\)\s*\{{\s*(?:super\(\s*\)\s*;\s*)?\}}[ \t]*\n", "\n", new)
                for imp in ("java.sql.Types", "org.hibernate.type.descriptor.jdbc.JdbcType",
                            "org.hibernate.type.descriptor.jdbc.spi.JdbcTypeRegistry"):
                    new = add_import(new, imp)
                new = drop_unused_imports(new, ["org.hibernate.type.StandardBasicTypes"])
                notes.append(f"registerHibernateType -> resolveSqlTypeDescriptor ({len(rules)} rule(s))")
            # 2b. STRING mappings must stay String for length 1 (also repairs dialects converted by spring-migrate < 2.3.1)
            fixed = _ensure_string_jdbc_types(new)
            if fixed != new:
                new = fixed
                notes.append("CHAR(1)/VARCHAR(1) read as String like in Hibernate 5")
            # 3. supportsSequences() (removed) -> getSequenceSupport()
            sm = _SUPPORTS_SEQ_RX.search(new)
            if sm and sm.group(2) == "true" and _SEQUENCE_BASES.search(base):
                new = new[:sm.start()] + new[sm.end():]
                new = re.sub(r"\n([ \t]*\n){2,}", "\n\n", new)
                notes.append(f"supportsSequences() removed ({base} has sequence support in Hibernate 6)")
            elif sm and sm.group(2) == "false" and "getSequenceSupport" not in new:
                i1 = sm.group(1)
                i2 = i1 + ("\t" if i1.startswith("\t") else "    ")
                new = (new[:sm.start()] + f"{i1}@Override\n{i1}public SequenceSupport getSequenceSupport() {{\n"
                       f"{i2}return NoSequenceSupport.INSTANCE;\n{i1}}}\n" + new[sm.end():])
                new = add_import(add_import(new, "org.hibernate.dialect.sequence.NoSequenceSupport"),
                                 "org.hibernate.dialect.sequence.SequenceSupport")
                notes.append("supportsSequences() false -> getSequenceSupport() NoSequenceSupport")
            for api in _REMOVED_DIALECT_API:
                if re.search(rf"\b{api}\s*\(", new):
                    todo.append(f"{rel(p, root)}: {api}(...) no longer exists in Hibernate 6 Dialect - port it "
                                f"(see the Hibernate 6.0 migration guide, 'Dialect' section)")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: Hibernate 6 dialect API ({'; '.join(notes) or 'updated'})")
    return changes, todo


def fix_hibernate_props(root: Path, db2_platform: str | None = None) -> list[str]:
    changes = []
    for p in config_files(root) + [x for x in walk(root) if x.name == "persistence.xml"]:
        t = read(p) or ""
        new = re.sub(r"org\.hibernate\.dialect\.(\w+Dialect)\b",
                     lambda m: "org.hibernate.dialect." + (h6_dialect(m.group(1), db2_platform) or m.group(1)), t)
        new = re.sub(r"(?m)^[ \t]*[\w.\-]*new[_-]generator[_-]mappings[\w.\-]*\s*[=:].*\r?\n?", "", new)
        new = re.sub(r'(?m)^[ \t]*<property\s+name="hibernate\.id\.new_generator_mappings"[^>]*/>[ \t]*\r?\n?', "", new)
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: removed Hibernate 5 dialects/settings (version-specific dialect -> generic, new_generator_mappings dropped)")
    return changes


def _sdkman_java(major: int, vendor: str) -> str | None:
    data = http_get("https://api.sdkman.io/2/candidates/java/linux/versions/all")
    if not data:
        return None
    ids = data.decode("utf-8", "replace").split(",")
    c = [i for i in ids if re.match(rf"{major}(\.|$)", i) and i.endswith("-" + vendor) and "fx" not in i and "crac" not in i]
    return max(c, key=lambda v: vtuple(v.split("-")[0].replace("+", "."))) if c else None


def fix_containers_and_ci(root: Path, java: int) -> tuple[list[str], list[str]]:
    """Replaces what fix_ci_java only reported: deprecated openjdk images and JDK pins in other CI systems."""
    changes, todo = [], []
    img = lambda kind, alpine: f"eclipse-temurin:{java}-{kind}" + ("-alpine" if alpine else "")
    def images(text: str) -> str:
        text = re.sub(r"\bmaven:3(?:\.[\d.]+)?-(?:openjdk|jdk|adoptopenjdk|amazoncorretto|eclipse-temurin)-(?:8|11)(?:-slim)?\b",
                      f"maven:3.9-eclipse-temurin-{java}", text)
        text = re.sub(r"\bgradle:(\d+)(?:\.[\d.]+)?-jdk(?:8|11)\b", lambda m: f"gradle:8-jdk{java}" if int(m.group(1)) < 8 else f"gradle:{m.group(1)}-jdk{java}", text)
        text = re.sub(r"\b(?:docker\.io/)?(?:library/)?openjdk:(?:8|11|17|21)(?:[\w.\-]*)",
                      lambda m: img("jdk" if "jre" not in m.group(0) else "jre", "alpine" in m.group(0)), text)
        text = re.sub(r"\badoptopenjdk(?:/openjdk(?:8|11))?:[\w.\-]+", lambda m: img("jre" if "jre" in m.group(0) else "jdk", "alpine" in m.group(0)), text)
        return text
    for p in walk(root):
        t = read(p)
        if t is None:
            continue
        new = t
        is_docker = p.name == "Dockerfile" or p.name.startswith("Dockerfile.") or p.suffix == ".dockerfile"
        if is_docker:
            new = "\n".join(images(l) if l.lstrip().upper().startswith("FROM") else l for l in t.splitlines()) + ("\n" if t.endswith("\n") else "")
        elif p.name in ("Jenkinsfile", ".gitlab-ci.yml", "bitbucket-pipelines.yml", "azure-pipelines.yml", ".travis.yml", "docker-compose.yml",
                        "docker-compose.yaml", "compose.yml", "compose.yaml", ".drone.yml", "cloudbuild.yaml", ".circleci/config.yml") or \
                (p.parent.name == ".circleci" and p.suffix in (".yml", ".yaml")):
            new = images(t)
            new = re.sub(r"(\bjdk\s*\(?\s*['\"])(?:jdk-?)?(?:1\.)?(?:8|11)(['\"])", rf"\g<1>jdk{java}\g<2>", new)
            new = re.sub(r"(?m)^(\s*jdk:\s*)(?:open|oracle)jdk(?:8|11)\s*$", rf"\g<1>openjdk{java}", new)
            new = re.sub(r"(jdkVersionOption:\s*['\"]?)1\.(?:8|11)(['\"]?)", rf"\g<1>1.{java}\g<2>", new)
            new = re.sub(r"(versionSpec:\s*['\"]?)(?:8|11)(['\"]?)", rf"\g<1>{java}\g<2>", new)
            new = re.sub(r"\bcimg/openjdk:(?:8|11)[\w.]*", f"cimg/openjdk:{java}.0", new)
            if p.name == "Jenkinsfile" and new != t and re.search(r"\bjdk\s*\(?\s*['\"]jdk", new):
                todo.append(f"{rel(p, root)}: now asks Jenkins for tool `jdk{java}` - make sure that JDK tool is configured on the controller")
        elif p.name == ".sdkmanrc":
            m = re.search(r"(?m)^java=(?:1\.)?(?:8|11)[\w.+]*-(\w+)\s*$", t)
            if m:
                v = _sdkman_java(java, m.group(1))
                if v:
                    new = re.sub(r"(?m)^java=.*$", f"java={v}", t)
                else:
                    todo.append(f"{rel(p, root)}: pins JDK {m.group(0).split('=')[1]} - set a JDK {java} identifier (`sdk list java`)")
        elif p.name == ".tool-versions":
            m = re.search(r"(?m)^java\s+(\S+)", t)
            if m and re.search(r"(?:^|-)(?:1\.)?(?:8|11)(?:\.|$)", m.group(1)):
                vendor = m.group(1).split("-")[0] if "-" in m.group(1) else "temurin"
                new = re.sub(r"(?m)^java\s+\S+", f"java latest:{vendor}-{java}", t)
                todo.append(f"{rel(p, root)}: set to `latest:{vendor}-{java}`; run `asdf install java latest:{vendor}-{java}` and pin the exact version")
        if write_if_changed(p, t, new):
            changes.append(f"{rel(p, root)}: JDK images/tools -> Java {java}")
    return changes, todo


def fix_build_wrappers(root: Path, boot_line: str) -> list[str]:
    changes = []
    mw = root / ".mvn/wrapper/maven-wrapper.properties"
    if mw.exists():
        t = read(mw) or ""
        m = re.search(r"apache-maven-([\d.]+)-bin", t)
        if m and vtuple(m.group(1)) < (3, 6, 3):
            mv = latest_patch("org.apache.maven", "apache-maven", "3.9", "3.9.11")
            new = t.replace(m.group(1), mv)
            new = re.sub(r"(?m)^distributionSha256Sum=.*\r?\n?", "", new)
            if write_if_changed(mw, t, new):
                changes.append(f"{rel(mw, root)}: Maven wrapper {m.group(1)} -> {mv} (Boot 3+ needs 3.6.3+)")
    gw = root / "gradle/wrapper/gradle-wrapper.properties"
    if gw.exists():
        t = read(gw) or ""
        m = re.search(r"gradle-([\d.]+)-(bin|all)\.zip", t)
        need = (8, 14) if boot_line.startswith("4") else (7, 6, 4)
        if m and vtuple(m.group(1))[:len(need)] < need:
            gv = "8.14.3"
            new = t.replace(f"gradle-{m.group(1)}-", f"gradle-{gv}-")
            new = re.sub(r"(?m)^distributionSha256Sum=.*\r?\n?", "", new)
            if write_if_changed(gw, t, new):
                changes.append(f"{rel(gw, root)}: Gradle wrapper {m.group(1)} -> {gv} (Boot {boot_line} minimum)")
    return changes


def fix_spring_cloud_train(root: Path, boot_line: str) -> list[str]:
    changes = []
    for bf in build_files(root):
        t = read(bf) or ""
        if "spring-cloud" not in t:
            continue
        want = cloud_version_for(boot_line)
        new = re.sub(r"(<spring-cloud(?:-dependencies)?\.version>)[^<]+(</spring-cloud(?:-dependencies)?\.version>)", rf"\g<1>{want}\g<2>", t)
        new = re.sub(r"(<artifactId>spring-cloud-dependencies</artifactId>\s*<version>)(?!\$\{)[^<]+(</version>)", rf"\g<1>{want}\g<2>", new)
        new = re.sub(r"(springCloudVersion['\"]?\s*[,=:]\s*\(?\s*['\"])[^'\"]+(['\"])", rf"\g<1>{want}\g<2>", new)
        new = re.sub(r"(spring-cloud-dependencies:)[\w.\-]+(['\"])", rf"\g<1>{want}\g<2>", new)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: Spring Cloud release train -> {want} (matches Boot {boot_line})")
    gp = root / "gradle.properties"
    if gp.exists():
        t = read(gp) or ""
        new = re.sub(r"(?m)^(springCloudVersion\s*=\s*).*$", rf"\g<1>{cloud_version_for(boot_line)}", t)
        if write_if_changed(gp, t, new):
            changes.append(f"gradle.properties: springCloudVersion -> {cloud_version_for(boot_line)}")
    return changes


def bump_boot(root: Path, version: str) -> list[str]:
    changes = []
    for bf in build_files(root):
        t = read(bf) or ""
        new = re.sub(r"(<artifactId>spring-boot-(?:starter-parent|dependencies)</artifactId>\s*<version>)(?!\$\{)[^<]+(</version>)", rf"\g<1>{version}\g<2>", t)
        new = re.sub(r"(<spring-boot(?:-dependencies)?\.version>)[^<]+(</spring-boot(?:-dependencies)?\.version>)", rf"\g<1>{version}\g<2>", new)
        new = re.sub(r"(<artifactId>spring-boot-maven-plugin</artifactId>\s*<version>)(?!\$\{)[^<]+(</version>)", rf"\g<1>{version}\g<2>", new)
        new = re.sub(r"(id\s*\(?\s*['\"]org\.springframework\.boot['\"]\s*\)?\s*version\s*\(?\s*['\"])[^'\"]+(['\"])", rf"\g<1>{version}\g<2>", new)
        new = re.sub(r"(springBootVersion\s*=\s*['\"])[^'\"]+(['\"])", rf"\g<1>{version}\g<2>", new)
        new = re.sub(r"(spring-boot-(?:dependencies|gradle-plugin):)[\w.\-]+(['\"])", rf"\g<1>{version}\g<2>", new)
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: Spring Boot -> {version}")
    for name in ("gradle.properties", "gradle/libs.versions.toml"):
        f = root / name
        if f.exists():
            t = read(f) or ""
            new = re.sub(r"(?m)^(\s*(?:springBootVersion|spring-boot|springBoot)\s*=\s*['\"]?)[\d.]+[\w.\-]*(['\"]?)", rf"\g<1>{version}\g<2>", t)
            if write_if_changed(f, t, new):
                changes.append(f"{name}: Spring Boot -> {version}")
    return changes


def fix_third_party(root: Path) -> list[str]:
    changes = []
    for bf in build_files(root):
        t = read(bf) or ""
        new = t
        m = re.search(r"<(org\.)?mapstruct\.version>([^<]+)<", new)
        if m and vtuple(m.group(2)) < (1, 5, 5):
            mv = latest_patch("org.mapstruct", "mapstruct", "1.6", "1.6.3")
            new = new.replace(m.group(0), m.group(0).replace(m.group(2), mv))
        # Lombok pinned inside annotationProcessorPaths: follow Boot's managed version
        new = re.sub(r"(<groupId>org\.projectlombok</groupId>\s*<artifactId>lombok</artifactId>\s*<version>)1\.18\.(?:[0-9]|1\d|2\d)(</version>)",
                     r"\g<1>${lombok.version}\g<2>", new)
        # Querydsl needs the jakarta classifier from Boot 3 on
        def qd(mm):
            b = mm.group(0)
            if "<classifier>" in b:
                # querydsl-apt:jpa registers the javax JPA processor inside javac -> "NoClassDefFoundError: javax/persistence/Entity"
                if not re.search(r"<artifactId>querydsl-(?:apt|jpa)</artifactId>", b):
                    return b
                out = re.sub(r"<classifier>\s*(?:jpa|general)\s*</classifier>", "<classifier>jakarta</classifier>", b)
                v = _first_tag(out, "version")
                if not v and "<classifier>jakarta</classifier>" in out:
                    # managed versions do not apply to a classified dependency (also repairs earlier runs that left it out)
                    return out.replace("<classifier>jakarta</classifier>", "<version>5.1.0</version>\n      <classifier>jakarta</classifier>", 1)
                if out != b and v and not v.startswith("${") and vtuple(v)[0] < 5:
                    out = out.replace(f"<version>{v}</version>", "<version>5.1.0</version>", 1)   # jakarta classifier exists from 5.0
                return out
            out = re.sub(r"(<artifactId>querydsl-(?:apt|jpa)</artifactId>)", r"\1\n      <classifier>jakarta</classifier>", b, count=1)
            if not re.search(r"<version>", out):
                # managed versions do not apply to a classified dependency: it needs its own (Boot 3.5/4.x manage 5.1.0)
                out = out.replace("<classifier>jakarta</classifier>", "<version>5.1.0</version>\n      <classifier>jakarta</classifier>", 1)
            return out
        new = re.sub(r"<(dependency|path)>(?:(?!<\1>).)*?<groupId>com\.querydsl</groupId>(?:(?!<\1>).)*?</\1>", qd, new, flags=re.S)
        new = re.sub(r"(['\"]com\.querydsl:querydsl-(?:apt|jpa)(?::[\d.]+)?)(['\"])", r"\1:jakarta\2", new) if "querydsl" in new and ":jakarta" not in new and bf.name != "pom.xml" else new
        if write_if_changed(bf, t, new):
            changes.append(f"{rel(bf, root)}: third-party libraries -> Jakarta-compatible versions (MapStruct/Lombok/Querydsl)")
    return changes


# ---- spring-boot-properties-migrator ----------------------------------------
PROPS_MIGRATOR = ("org.springframework.boot", "spring-boot-properties-migrator")


def add_properties_migrator(root: Path) -> dict[Path, str]:
    """Temporarily add spring-boot-properties-migrator (runtime) to every module that uses Boot. Returns originals."""
    saved = {}
    for bf in build_files(root):
        t = read(bf) or ""
        if "spring-boot-starter" not in t or "spring-boot-properties-migrator" in t:
            continue
        saved[bf] = t
        write_file(bf, build_add_dep(bf, t, *PROPS_MIGRATOR, scope="runtime"))
    return saved


def restore_files(saved: dict[Path, str]):
    for p, t in saved.items():
        write_file(p, t)


def parse_properties_migrator(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """-> ({old: replacement}, {key: reason}) from PropertiesMigrationListener output."""
    renames, gone = {}, {}
    for m in re.finditer(r"Key:\s*(\S+)\s+(?:Line:\s*\d+\s+)?Replacement:\s*(\S+)", text):
        renames[m.group(1)] = m.group(2)
    for m in re.finditer(r"Key:\s*(\S+)\s+(?:Line:\s*\d+\s+)?Reason:\s*([^\n]+)", text):
        if m.group(1) not in renames:
            gone[m.group(1)] = m.group(2).strip()
    return renames, gone


def collect_test_output(root: Path, log: Path) -> str:
    parts = [read(log) or ""]
    for d in module_outputs(root, "target/surefire-reports", "target/failsafe-reports"):
        parts += [read(p) or "" for p in sorted(d.glob("*-output.txt"))]
    for d in module_outputs(root, "build/test-results"):
        parts += [read(p) or "" for p in sorted(d.rglob("TEST-*.xml"))]
    return "\n".join(parts)


def apply_property_renames(root: Path, renames: dict[str, str]) -> list[str]:
    changes = []
    for f in config_files(root):
        c = ConfigFile(f)
        n = 0
        for old, newk in renames.items():
            for e in c.keys_matching(re.escape(old) + r"$"):
                doc = c.remove(e["key"])
                c.put(newk, e["value"], doc=doc or 0)
                n += 1
        if n and c.save():
            changes.append(f"{rel(f, root)}: {n} property rename(s) reported by spring-boot-properties-migrator")
    return changes


# ---- jars that still need javax.* -----------------------------------------
JAVAX_EE_BYTES = re.compile(rb"javax/(?:servlet|persistence|validation|transaction(?!/xa)|ws/rs|xml/bind|mail|jms|inject|json|websocket|el|enterprise|activation|interceptor|jws|annotation/(?:PostConstruct|PreDestroy|Resource|Priority))/")


def javax_jars(classpath: list[str], direct: set[str] | None = None) -> list[str]:
    """Jars declared directly in the build whose classes reference javax.* EE types and no jakarta.* at all.
    (Transitive libraries such as commons-logging or Micrometer keep optional javax integrations; those are not flagged.)"""
    import zipfile
    bad = []
    for jar in classpath:
        if not jar.endswith(".jar") or re.search(r"/javax/|/jakarta\.|/javax\.", jar):
            continue
        if direct is not None and not any(Path(jar).name.startswith(a + "-") for a in direct):
            continue
        try:
            with zipfile.ZipFile(jar) as z:
                javax = jakarta = False
                for n in z.namelist():
                    if n.endswith(".class") and not n.startswith(("META-INF/versions/",)):
                        b = z.read(n)
                        javax = javax or JAVAX_EE_BYTES.search(b) is not None
                        jakarta = jakarta or b"jakarta/" in b
                        if jakarta:
                            break
                if javax and not jakarta:
                    bad.append(jar)
        except Exception:
            continue
    return bad


# --------------------------------------------------------------------------- #
# Company / internal dependencies (Artifactory, Nexus ...)
#
# A company parent POM or BOM that brings Spring Boot, and internal libraries built against one Boot line, are not
# upgraded by OpenRewrite. We resolve them through the project's own Maven (so settings.xml, mirrors and encrypted
# credentials work), classify every available version by what it was built against, and pick per stage the newest
# version that matches. The result is a plan file you can review/edit (or answer interactively).
# --------------------------------------------------------------------------- #
DEP_PLAN_FILE = "dependency-plan.json"
# Fully qualified goals: an unqualified `dependency:resolve` makes Maven look up the plugin's latest version in every
# repository first (slow behind a corporate Artifactory).
DEP_PLUGIN = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1"
HIBERNATE_LINE = "2.7-hibernate"   # plan key applied in the OpenJPA -> Hibernate stage (Boot 2.7, javax)
PLAN_LINES = (HIBERNATE_LINE, "3.5", "4.0", "4.1")
# handled by OpenRewrite / the codemods / Boot's own dependency management
DEP_SKIP_GROUPS = ("org.springframework", "io.springfox", "org.springdoc", "org.slf4j", "ch.qos.logback", "org.apache.logging.log4j", "com.netflix", "org.powermock", "org.apache.openjpa", "org.apache.httpcomponents",
                   "javax.", "jakarta.", "org.junit", "junit", "org.openrewrite", "io.micrometer", "org.hibernate", "com.h2database")
PUBLIC_GROUPS = ("org.apache", "com.fasterxml", "com.google", "org.projectlombok", "org.mockito", "org.postgresql", "com.mysql", "mysql",
                 "org.mariadb", "io.github.resilience4j", "org.springdoc", "org.slf4j", "ch.qos", "org.yaml", "org.assertj", "org.hamcrest",
                 "org.flywaydb", "org.liquibase", "io.projectreactor", "io.netty", "org.aspectj", "org.mapstruct", "com.querydsl",
                 "org.testcontainers", "io.swagger", "org.thymeleaf", "org.webjars", "com.zaxxer", "org.jboss", "org.glassfish", "org.eclipse",
                 "com.sun", "org.codehaus", "commons-", "io.jsonwebtoken", "org.bouncycastle", "com.nimbusds", "net.", "io.", "com.github.")


@dataclass
class DepRef:
    kind: str                 # parent | bom | dependency
    group: str
    artifact: str
    version: str
    prop: str | None          # property that holds the version, if any
    files: list = field(default_factory=list)


def _pom_props(text: str) -> dict:
    m = re.search(r"<properties>(.*?)</properties>", text, re.S)
    return dict(re.findall(r"<([\w.\-]+)>\s*([^<]*?)\s*</\1>", m.group(1))) if m else {}


def collect_dependency_refs(root: Path) -> list[DepRef]:
    """Parents, imported BOMs and explicitly versioned dependencies that are not Spring/Boot itself."""
    refs: dict[tuple, DepRef] = {}
    props: dict[str, str] = {}
    poms = [p for p in build_files(root) if p.name == "pom.xml"]
    for p in poms:
        props.update(_pom_props(read(p) or ""))

    own = reactor_coords(root)

    def add(kind, g, a, v, p):
        if not (g and a and v) or g.startswith(DEP_SKIP_GROUPS) or (g, a) in own:
            return
        prop = None
        m = re.fullmatch(r"\$\{([\w.\-]+)\}", v.strip())
        if m:
            prop = m.group(1)
            v = props.get(prop, "")
            if not v or "${" in v:
                return
        r = refs.setdefault((kind, g, a), DepRef(kind, g, a, v.strip(), prop))
        r.files.append(rel(p, root))
    for p in poms:
        t = read(p) or ""
        pm = re.search(r"<parent>(.*?)</parent>", t, re.S)
        if pm:
            add("parent", _first_tag(pm.group(1), "groupId"), _first_tag(pm.group(1), "artifactId"), _first_tag(pm.group(1), "version"), p)
        for dm in re.finditer(r"<dependencyManagement>(.*?)</dependencyManagement>", t, re.S):
            for d in re.finditer(r"<dependency>(.*?)</dependency>", dm.group(1), re.S):
                b = d.group(1)
                kind = "bom" if "<scope>import</scope>" in b else "dependency"
                add(kind, _first_tag(b, "groupId"), _first_tag(b, "artifactId"), _first_tag(b, "version"), p)
        for s, e, g, a in pom_dependency_blocks(t):
            add("dependency", g, a, _first_tag(t[s:e].split("<exclusions>")[0], "version"), p)
        # dependencies of plugins (exec:java generators, code generators ...) run with the build: a company library pinned
        # there would mix Boot 2 jars (e.g. Logback 1.2) into a Boot 3 build
        for pm in re.finditer(r"<plugin>.*?</plugin>", t, re.S):
            for d in re.finditer(r"<(?:dependency|path)>(.*?)</(?:dependency|path)>", pm.group(0), re.S):
                b = d.group(1).split("<exclusions>")[0]
                add("dependency", _first_tag(b, "groupId"), _first_tag(b, "artifactId"), _first_tag(b, "version"), p)
    for p in build_files(root):
        if p.name == "pom.xml":
            continue
        for m in re.finditer(r"['\"]([\w.\-]+):([\w.\-]+):([\w.\-]+)['\"]", read(p) or ""):
            add("dependency", m.group(1), m.group(2), m.group(3), p)
    return list(refs.values())


def is_internal(group: str, internal_groups: list[str], root_group: str | None) -> bool:
    if any(group == g or group.startswith(g + ".") for g in internal_groups):
        return True
    if root_group:
        top = ".".join(root_group.split(".")[:2])
        if group == top or group.startswith(top + "."):
            return True
    return not group.startswith(PUBLIC_GROUPS)


class MavenRepo:
    """Resolves artifacts through `mvn` with the project's settings (Artifactory/Nexus auth, mirrors) into the local repo."""

    def __init__(self, root: Path, exe: str, extra: list[str], env: dict, log_dir: Path):
        self.root, self.exe, self.extra, self.env, self.log_dir = root, exe, extra, env, log_dir
        self._local = None
        self.timings: list[tuple] = []
        self.problems: dict[str, str] = {}
        self.traffic: dict[str, dict] = {}
        self.refresh = False

    def local(self) -> Path:
        """Local repository from -Dmaven.repo.local, the -s settings file, ~/.m2/settings.xml or $M2_HOME - without
        starting Maven (help:evaluate costs a JVM start plus plugin resolution)."""
        if self._local is None:
            self._local = local_repository(self.extra, self.env)
        return self._local

    def _repositories_block(self) -> str:
        t = read(self.root / "pom.xml") or ""
        m = re.search(r"<repositories>.*?</repositories>", t, re.S)
        return m.group(0) if m else ""

    def resolve(self, items: list[tuple], name: str, update: bool = False):
        """items: (group, artifact, version-or-range, type). Failures of single items are tolerated."""
        if not items:
            return
        work = self.log_dir / f"resolve-{name}"
        work.mkdir(parents=True, exist_ok=True)
        for i, (g, a, v, t) in enumerate(items):   # one pom per item, so a missing artifact does not hide the others
            d = work / str(i)
            d.mkdir(exist_ok=True)
            dep = (f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version><type>{t}</type>"
                   f"<exclusions><exclusion><groupId>*</groupId><artifactId>*</artifactId></exclusion></exclusions></dependency>")
            (d / "pom.xml").write_text(
                '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
                f'<groupId>spring-migrate</groupId><artifactId>probe-{i}</artifactId><version>1</version><packaging>pom</packaging>'
                f'{self._repositories_block()}<dependencies>{dep}</dependencies></project>', encoding="utf-8")
        # a reactor build resolves everything in one Maven start
        modules = "".join(f"<module>{i}</module>" for i in range(len(items)))
        (work / "pom.xml").write_text(
            '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
            '<groupId>spring-migrate</groupId><artifactId>probe</artifactId><version>1</version><packaging>pom</packaging>'
            f'<modules>{modules}</modules></project>', encoding="utf-8")
        # -T: the probes are independent, resolve them concurrently (network-latency bound).
        # -U only where new versions must be seen (metadata); exact versions need no update check.
        # No -U by default: Maven re-reads version lists older than the repositories' update policy (daily) anyway, and
        # forcing it makes Artifactory recompute every list across all its remote repositories.
        # Transfer progress stays on (no -ntp): it tells which repository the time goes to.
        # bounded network waits (Maven's own default: 30 minutes for a server that accepts and then does not answer)
        cmd = [self.exe, "-B", "-fae", "-T", str(max(1, min(8, len(items)))), "-f", str(work / "pom.xml"), f"{DEP_PLUGIN}:resolve",
               "-Daether.connector.connectTimeout=30000", "-Daether.connector.requestTimeout=300000", "-Dmaven.wagon.rto=300000"]
        if update and self.refresh:
            cmd.insert(1, "-U")
        log = self.log_dir / f"resolve-{name}.log"
        t0 = time.time()
        run(cmd + self.extra, work, log, self.env, label=f"company dependencies: {name}")
        self.timings.append((name, len(items), time.time() - t0))
        self.problems.update(repository_problems(log))
        for repo_id, st in repository_traffic(log).items():
            agg = self.traffic.setdefault(repo_id, {"requests": 0, "seconds": 0.0, "bytes": 0})
            for k in agg:
                agg[k] += st[k]

    def versions(self, g: str, a: str) -> list[str]:
        d = self.local() / g.replace(".", "/") / a
        vs = set()
        for m in d.glob("maven-metadata*.xml"):
            vs.update(re.findall(r"<version>([^<]+)</version>", read(m) or ""))
        return sorted((v for v in vs if "SNAPSHOT" not in v), key=vtuple)

    def path(self, g, a, v, ext) -> Path:
        return self.local() / g.replace(".", "/") / a / v / f"{a}-{v}.{ext}"


def local_repository(extra: list[str], env: dict) -> Path:
    for i, a in enumerate(extra):
        if a.startswith("-Dmaven.repo.local="):
            return Path(a.split("=", 1)[1]).expanduser()
    settings = []
    for i, a in enumerate(extra):
        if a in ("-s", "--settings") and i + 1 < len(extra):
            settings.append(Path(extra[i + 1]).expanduser())
        elif a.startswith("--settings="):
            settings.append(Path(a.split("=", 1)[1]).expanduser())
    settings.append(Path.home() / ".m2/settings.xml")
    for home in (env.get("MAVEN_HOME"), env.get("M2_HOME")):
        if home:
            settings.append(Path(home) / "conf/settings.xml")
    for f in settings:
        m = re.search(r"<localRepository>\s*([^<]+?)\s*</localRepository>", read(f) or "") if f.exists() else None
        if m:
            v = re.sub(r"\$\{user\.home\}", str(Path.home()), m.group(1))
            v = re.sub(r"\$\{env\.(\w+)\}", lambda x: env.get(x.group(1), ""), v)
            return Path(v).expanduser()
    return Path.home() / ".m2/repository"


_SIZE = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9}


def repository_traffic(log: Path) -> dict[str, dict]:
    """Per repository: downloads and estimated transfer time, from Maven's 'Downloaded from <id>: url (1.2 kB at 3.4 kB/s)'."""
    out: dict[str, dict] = {}
    for m in re.finditer(r"Downloaded from ([\w.\-]+): \S+ \(([\d.,]+) (B|kB|KB|MB|GB) at ([\d.,]+) (B|kB|KB|MB|GB)/s\)", read(log) or ""):
        size = float(m.group(2).replace(",", ".")) * _SIZE[m.group(3)]
        speed = float(m.group(4).replace(",", ".")) * _SIZE[m.group(5)]
        st = out.setdefault(m.group(1), {"requests": 0, "seconds": 0.0, "bytes": 0})
        st["requests"] += 1
        st["bytes"] += int(size)
        st["seconds"] += size / speed if speed else 0.0
    return out


def repository_problems(log: Path) -> dict[str, str]:
    """Repositories that failed or timed out during resolution -> reason (these are what make resolution slow)."""
    out = {}
    text = read(log) or ""
    for m in re.finditer(r"(?:Could not transfer|Failed to transfer|Could not (?:resolve|retrieve)).*?(?:from/to|from) ([\w.\-]+) \(([^)]+)\)[:\s]*([^\n]*)", text):
        reason = m.group(3).strip()
        if not re.search(r"\b404\b|not found|was cached in the local repository", reason, re.I):   # missing artifacts are normal
            out[f"{m.group(1)} ({m.group(2)})"] = reason[:160]
    return out


def _resolve_prop(v: str, props: dict) -> str:
    for _ in range(5):
        v2 = re.sub(r"\$\{([\w.\-]+)\}", lambda m: props.get(m.group(1), m.group(0)), v)
        if v2 == v:
            break
        v = v2
    return v


def built_against(repo: MavenRepo, g: str, a: str, v: str, depth: int = 0) -> dict:
    """What a published artifact was built against: {'boot': '3.5.16'|None, 'spring': '6'|None, 'ee': 'javax'|'jakarta'|None,
    'autoconfig': 'spring.factories'|'imports'|None, 'found': bool}."""
    info = {"boot": None, "spring": None, "ee": None, "autoconfig": None, "found": False, "chain": [], "openjpa": False, "hibernate": None}
    pom = repo.path(g, a, v, "pom")
    text = read(pom) if pom.exists() else None
    if text is None:
        return info
    info["found"] = True
    props = _pom_props(text)
    props.setdefault("project.version", v)
    pm = re.search(r"<parent>(.*?)</parent>", text, re.S)
    if pm:
        pg, pa, pv = (_first_tag(pm.group(1), x) for x in ("groupId", "artifactId", "version"))
        info["chain"].append(f"{pg}:{pa}:{pv}")
        props.setdefault("project.parent.version", pv)
        if pg == "org.springframework.boot" and pa in ("spring-boot-starter-parent", "spring-boot-dependencies", "spring-boot-parent"):
            info["boot"] = pv
        elif depth < 8:
            up = built_against(repo, pg, pa, pv, depth + 1)
            info["boot"] = info["boot"] or up["boot"]
            info["spring"] = up["spring"]
            info["ee"] = up["ee"]
            info["chain"] += up["chain"]
            info["openjpa"] = up["openjpa"]          # dependencies declared in a parent are inherited
            info["hibernate"] = up["hibernate"]
    for d in re.finditer(r"<dependency>(.*?)</dependency>", text, re.S):
        b = d.group(1)
        dg, da, dv = _first_tag(b, "groupId"), _first_tag(b, "artifactId"), _resolve_prop(_first_tag(b, "version"), props)
        if dg == "org.springframework.boot" and dv and "${" not in dv and not info["boot"]:
            info["boot"] = dv
        if dg == "org.springframework" and dv and "${" not in dv and da.startswith("spring-"):
            info["spring"] = dv.split(".")[0]
        if dg == "org.apache.openjpa":
            info["openjpa"] = True
        if da == "hibernate-core" and dg in ("org.hibernate", "org.hibernate.orm"):
            info["hibernate"] = dv.split(".")[0] if dv and "${" not in dv else ("6+" if dg == "org.hibernate.orm" else "5")
        if dg.startswith("jakarta.") or dg == "org.glassfish.jakarta":
            info["ee"] = "jakarta"
        elif re.match(r"javax\.(servlet|persistence|validation|transaction|ws\.rs|xml\.bind|mail|jms|inject)", dg) and info["ee"] != "jakarta":
            info["ee"] = "javax"
    jar = repo.path(g, a, v, "jar")
    if jar.exists():
        import zipfile
        try:
            with zipfile.ZipFile(jar) as z:
                names = set(z.namelist())
                if "META-INF/spring/org.springframework.boot.autoconfigure.AutoConfiguration.imports" in names:
                    info["autoconfig"] = "imports"
                elif "META-INF/spring.factories" in names and b"EnableAutoConfiguration" in z.read("META-INF/spring.factories"):
                    info["autoconfig"] = "spring.factories"
                javax = jakarta = uses_hibernate = False
                for n in names:
                    if n.endswith(".class") and not n.startswith("META-INF/versions/"):
                        bts = z.read(n)
                        # OpenJPA API use or enhanced entities (PersistenceCapable is added by the enhancer)
                        info["openjpa"] = info["openjpa"] or b"org/apache/openjpa/" in bts
                        uses_hibernate = uses_hibernate or b"org/hibernate/" in bts
                        javax = javax or JAVAX_EE_BYTES.search(bts) is not None
                        jakarta = jakarta or re.search(rb"jakarta/(?:servlet|persistence|validation|transaction|ws/rs|xml/bind|annotation|inject)/", bts) is not None
                info["ee"] = "jakarta" if jakarta else ("javax" if javax else info["ee"])
                info["uses_hibernate"] = uses_hibernate
        except Exception:
            pass
    return info


def hibernate_of(info: dict) -> str | None:
    """Hibernate major a library was built for (explicit dependency, else implied by its Boot line)."""
    if info.get("hibernate") and info["hibernate"] not in ("6+",):
        return info["hibernate"]
    if info.get("boot"):
        return {"2": "5", "3": "6", "4": "7"}.get(info["boot"].split(".")[0])
    return info.get("hibernate")


def boot_line_of(info: dict) -> str:
    """'2', '3', '4', '3+' (Jakarta, Boot line unknown), 'neutral' (no Spring/EE coupling) or 'unknown'."""
    if not info["found"]:
        return "unknown"
    if info["boot"]:
        return info["boot"].split(".")[0]
    if info["spring"]:
        return {"5": "2", "6": "3", "7": "4"}.get(info["spring"], "unknown")
    if info["ee"] == "jakarta" or info["autoconfig"] == "imports":
        return "3+"
    if info["ee"] == "javax" or info["autoconfig"] == "spring.factories":
        return "2"
    return "neutral"


def _accepts(line: str, cls: str, info: dict, target: str) -> int:
    """Score how well a version fits a stage's Boot line (0 = not acceptable)."""
    if info.get("openjpa"):
        return 0  # the migration removes OpenJPA; a version that still needs it cannot work
    if line == HIBERNATE_LINE:  # OpenJPA stage: still Boot 2.7 / javax, but on Hibernate
        return {"2": 3, "neutral": 1}.get(cls, 0)
    major = line.split(".")[0]
    if cls == major:
        bv = info.get("boot")
        if bv and vtuple(bv)[:2] > vtuple(target)[:2]:
            return 0  # never go past the requested target
        if major == "3" and bv and vtuple(bv)[:2] > vtuple(line)[:2]:
            return 0
        return 3
    if cls == "3+":
        return 2
    if cls == "neutral":
        return 1
    if major == "4" and cls == "3":
        return 0
    return 0


DEP_CACHE_HOURS = 24


def _dep_cache_file(refs, target: str, openjpa_stage: bool, extra: list[str]) -> Path:
    import hashlib
    key = json.dumps([sorted((r.kind, r.group, r.artifact, r.version) for r in refs), target, openjpa_stage, extra], sort_keys=True)
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "spring-migrate" / "dependency-plans"
    return base / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")


def detect_dependency_plan(root: Path, repo: MavenRepo, target: str, internal_groups: list[str], say_=None,
                           openjpa_stage: bool = False) -> dict:
    """Cached for DEP_CACHE_HOURS per (references, target, Maven args): re-runs and resumes do not ask the repositories again."""
    say_ = say_ or say
    refs = collect_dependency_refs(root)
    cache = _dep_cache_file(refs, target, openjpa_stage, repo.extra) if refs else None
    if cache and cache.exists() and not repo.refresh and time.time() - cache.stat().st_mtime < DEP_CACHE_HOURS * 3600:
        try:
            plan = json.loads(cache.read_text(encoding="utf-8"))
            plan["internalGroups"] = internal_groups
            age = (time.time() - cache.stat().st_mtime) / 60
            say_(f"[deps] {len(refs)} reference(s): using the check from {age:.0f} min ago (cached; --refresh-dependency-versions to ask the repositories again)")
            return plan
        except (ValueError, OSError):
            pass
    plan = _detect_dependency_plan(root, repo, target, internal_groups, say_, openjpa_stage, refs)
    if cache and plan.get("dependencies") and not any(d.get("status", "").startswith("could not be resolved") for d in plan["dependencies"]):
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(plan), encoding="utf-8")
        except OSError:
            pass
    return plan


def _detect_dependency_plan(root: Path, repo: MavenRepo, target: str, internal_groups: list[str], say_, openjpa_stage: bool,
                            refs: list) -> dict:
    root_pom = re.sub(r"<parent>.*?</parent>", "", read(root / "pom.xml") or "", flags=re.S)
    root_group = _first_tag(root_pom, "groupId") or None
    lines = [l for l in ("3.5", "4.0", "4.1") if vtuple(l) <= vtuple(target)]
    if not refs:
        say_("[deps] no company parent, BOM or explicitly versioned library outside Spring found")
        return {"target": target, "internalGroups": internal_groups, "lines": [], "dependencies": []}
    say_(f"[deps] checking {len(refs)} parent/BOM/dependency reference(s) through your Maven settings")
    # 1) what the CURRENT versions were built against - usually already in the local repository from your builds.
    #    Only references coupled to Spring / Java EE / OpenJPA need a new version; the rest are not looked up at all.
    cur_items = [(r.group, r.artifact, r.version, "pom" if r.kind != "dependency" else "jar") for r in refs]
    missing = [it for it in cur_items if not repo.path(it[0], it[1], it[2], "pom").exists()
               or (it[3] == "jar" and not repo.path(it[0], it[1], it[2], "jar").exists())]
    if missing:
        say_(f"[deps]   1/3 fetching {len(missing)} current version(s) not in your local repository")
        repo.resolve(missing, "current")
    current = {(r.kind, r.group, r.artifact): built_against(repo, r.group, r.artifact, r.version) for r in refs}
    coupled = [r for r in refs if boot_line_of(current[(r.kind, r.group, r.artifact)]) not in ("neutral",)
               or current[(r.kind, r.group, r.artifact)]["openjpa"]]
    skipped = [r for r in refs if r not in coupled]
    if skipped:
        say_(f"[deps]   {len(skipped)} without Spring/Java EE coupling, left as they are: {', '.join(r.artifact for r in skipped[:8])}"
             f"{' ...' if len(skipped) > 8 else ''}")
    candidates = {(r.kind, r.group, r.artifact): [r.version] for r in skipped}
    if coupled:
        # 2) version lists. A RELEASE lookup reads maven-metadata.xml (all versions) and downloads ONE pom; a version
        #    range like [0,) would make Maven download the pom of every version in the range.
        say_(f"[deps]   2/3 reading available versions of {len(coupled)}: {', '.join(r.artifact for r in coupled[:6])}"
             f"{' ...' if len(coupled) > 6 else ''}")
        repo.resolve([(r.group, r.artifact, "RELEASE", "pom") for r in coupled], "metadata", update=True)
        to_fetch = []
        for r in coupled:
            newer = [v for v in repo.versions(r.group, r.artifact) if vtuple(v) > vtuple(r.version) and re.match(r"^[\d.]+(?:[.-](?:RELEASE|Final|GA))?$", v)]
            by_major: dict[str, str] = {}
            for v in newer:
                by_major[v.split(".")[0]] = v       # sorted ascending -> keeps the latest of each major
            cands = [r.version] + list(by_major.values())
            candidates[(r.kind, r.group, r.artifact)] = cands
            to_fetch += [(r.group, r.artifact, v, "pom" if r.kind != "dependency" else "jar") for v in cands[1:]]
        # 3) only the newest release of each newer major line, to see what it was built against
        to_fetch = [it for it in sorted(set(to_fetch)) if not repo.path(it[0], it[1], it[2], "pom").exists()
                    or (it[3] == "jar" and not repo.path(it[0], it[1], it[2], "jar").exists())]
        if to_fetch:
            say_(f"[deps]   3/3 downloading {len(to_fetch)} candidate version(s) to see what they were built against")
            repo.resolve(to_fetch, "candidates")
    for name, n, secs in repo.timings:
        say_(f"[deps]   {name}: {n} artifact(s) in {secs:.0f}s (log: {repo.log_dir / ('resolve-' + name + '.log')})")
    for repo_id, st in sorted(repo.traffic.items(), key=lambda kv: -kv[1]["seconds"])[:5]:
        say_(f"[deps]   repository {repo_id}: {st['requests']} download(s), ~{st['seconds']:.0f}s transferring")
    for r_, why in repo.problems.items():
        say_(f"[deps]   slow/unreachable repository {r_}: {why}")
    if repo.problems:
        say_("[deps]   -> every lookup waits for these. Add a <mirror> for them in your settings.xml (as your normal build does), "
             "or pass the same settings with --build-args \"-s settings.xml\"")
    all_infos = {(r.kind, r.group, r.artifact): {v: built_against(repo, r.group, r.artifact, v) for v in candidates[(r.kind, r.group, r.artifact)]}
                 for r in refs}
    via_libs = any(i[r.version]["openjpa"] for r, i in ((r, all_infos[(r.kind, r.group, r.artifact)]) for r in refs))
    if openjpa_stage or via_libs:
        lines = [HIBERNATE_LINE] + lines
    plan = {"target": target, "internalGroups": internal_groups, "lines": lines, "openjpaViaDependencies": via_libs, "dependencies": []}
    for r in refs:
        cands = candidates[(r.kind, r.group, r.artifact)]
        infos = all_infos[(r.kind, r.group, r.artifact)]
        cur = infos[r.version]
        cur_cls = boot_line_of(cur)
        entry = {"coordinate": f"{r.group}:{r.artifact}", "kind": r.kind, "current": r.version, "versionProperty": r.prop,
                 "files": r.files, "internal": is_internal(r.group, internal_groups, root_group),
                 "builtAgainst": {v: _describe(i) for v, i in infos.items()}, "upgrades": {}, "status": "",
                 "usesOpenJPA": cur["openjpa"]}
        if cur_cls in ("neutral",) and not cur["openjpa"]:
            entry["status"] = "no Spring/Java EE coupling - no change needed"
        elif cur_cls == "unknown":
            entry["status"] = "could not be resolved - check --build-args / settings.xml"
        else:
            missing = []
            for line in lines:
                best = None
                for v in sorted(cands, key=vtuple):
                    sc = _accepts(line, boot_line_of(infos[v]), infos[v], target)
                    if sc and (best is None or (sc, vtuple(v)) >= (best[0], vtuple(best[1]))):
                        best = (sc, v)
                if best and best[1] != r.version:
                    entry["upgrades"][line] = best[1]
                elif not best:
                    missing.append(line)
            if missing and not entry["upgrades"]:
                entry["status"] = f"NO compatible version found for Boot {', '.join(missing)} - needs a new release of this library"
            elif missing:
                entry["status"] = f"upgrade available, but nothing built for Boot {', '.join(missing)} (previous choice is kept there)"
            elif entry["upgrades"]:
                entry["status"] = "upgrade"
            else:
                entry["status"] = "current version already fits"
            if cur["openjpa"]:
                entry["status"] = "uses OpenJPA (removed by the migration); " + entry["status"]
            for line, v in entry["upgrades"].items():
                i = infos.get(v)
                if line.startswith("4") and i and i.get("uses_hibernate") and hibernate_of(i) in ("5", "6"):
                    entry["status"] += f"; {v} was built for Hibernate {hibernate_of(i)} and calls Hibernate APIs - Boot {line} ships Hibernate 7, test it"
        plan["dependencies"].append(entry)
    return plan


def _describe(i: dict) -> str:
    if not i["found"]:
        return "not resolvable"
    parts = []
    if i["boot"]:
        parts.append(f"Boot {i['boot']}")
    elif i["spring"]:
        parts.append(f"Spring {i['spring']}")
    if i["ee"]:
        parts.append(i["ee"])
    if i["autoconfig"]:
        parts.append(f"autoconfig via {i['autoconfig']}")
    if i.get("openjpa"):
        parts.append("OpenJPA")
    elif i.get("uses_hibernate") or i.get("hibernate"):
        parts.append(f"Hibernate {hibernate_of(i) or '?'}")
    return ", ".join(parts) or "no Spring/EE coupling"


def plan_lines(plan: dict) -> list[str]:
    if plan.get("lines"):
        return plan["lines"]
    keys = {k for d in plan.get("dependencies", []) for k in d.get("upgrades", {})}
    return [l for l in PLAN_LINES if l in keys or (l != HIBERNATE_LINE and vtuple(l) <= vtuple(plan.get("target", "4.1")))]


def render_dependency_plan(plan: dict) -> str:
    lines = plan_lines(plan)
    label = lambda l: "Boot 2.7 + Hibernate" if l == HIBERNATE_LINE else f"Boot {l}"
    L = ["## Company / internal dependencies", "",
         "| Dependency | Kind | Current | Built against | " + " | ".join(label(l) for l in lines) + " | Status |",
         "|---|---|---|---|" + "---|" * len(lines) + "---|"]
    for d in plan["dependencies"]:
        cols = [d["upgrades"].get(l, "-") for l in lines]
        L.append(f"| `{d['coordinate']}`{' (internal)' if d.get('internal') else ''} | {d['kind']} | {d['current']} | "
                 f"{d['builtAgainst'].get(d['current'], '')} | " + " | ".join(cols) + f" | {d['status']} |")
    L += ["", f"Edit `{DEP_PLAN_FILE}` (the `upgrades` per Boot line) and pass it with `--dependency-plan` to override.", ""]
    return "\n".join(L)


def interactive_plan(plan: dict, inp=input, out=print) -> dict:
    """Ask for every dependency that has Spring coupling which version to use per Boot line."""
    for d in plan["dependencies"]:
        if d["status"].startswith("no Spring") and not d["upgrades"]:
            continue
        out(f"\n{d['coordinate']} ({d['kind']}, current {d['current']}): {d['status']}")
        for v, desc in d["builtAgainst"].items():
            out(f"    {v:<14} {desc}")
        for line in plan_lines(plan):
            sugg = d["upgrades"].get(line, d["current"])
            ans = inp(f"  version for {'Boot 2.7 + Hibernate (OpenJPA stage)' if line == HIBERNATE_LINE else 'Boot ' + line} [{sugg}] (enter = accept, 'skip' = keep {d['current']}): ").strip()
            if ans.lower() == "skip":
                d["upgrades"].pop(line, None)
            elif ans:
                d["upgrades"][line] = ans
        d["status"] = "chosen interactively"
    return plan


def apply_dependency_plan(root: Path, plan: dict, line: str) -> list[str]:
    """Set the versions the plan chose for this Boot line (parent, BOM import, dependency, or the version property)."""
    changes = []
    for d in plan.get("dependencies", []):
        v = d.get("upgrades", {}).get(line)
        if not v:
            continue
        g, a = d["coordinate"].split(":")[:2]
        for bf in build_files(root):
            t = read(bf) or ""
            if a not in t:
                continue
            new = t
            if bf.name == "pom.xml":
                if d.get("versionProperty"):
                    new = re.sub(r"(<" + re.escape(d["versionProperty"]) + r">)[^<]*(</" + re.escape(d["versionProperty"]) + r">)",
                                 rf"\g<1>{v}\g<2>", new)
                blk = r"(<groupId>" + re.escape(g) + r"</groupId>\s*<artifactId>" + re.escape(a) + r"</artifactId>\s*<version>)(?!\$\{)[^<]+(</version>)"
                new = re.sub(blk, rf"\g<1>{v}\g<2>", new)
            else:
                new = re.sub(r"(['\"]" + re.escape(g) + ":" + re.escape(a) + r":)[\w.\-]+(['\"])", rf"\g<1>{v}\g<2>", new)
            if write_if_changed(bf, t, new):
                changes.append(f"{rel(bf, root)}: {d['coordinate']} -> {v} (built for "
                               f"{'Boot 2.7 + Hibernate' if line == HIBERNATE_LINE else 'Boot ' + line})")
    return changes


HELP_PLUGIN = "org.apache.maven.plugins:maven-help-plugin:3.5.1"


def _effective_pom(root: Path, exe: str, extra: list[str], env: dict, out: Path) -> tuple[int, str]:
    log = out.with_name(out.name + ".log")
    code = run([exe, "-B", "-ntp", "-fae", f"{HELP_PLUGIN}:effective-pom", f"-Doutput={out}"] + extra, root, log, env,
               label="effective POM")
    return code, read(log) or ""


def managed_versions(root: Path, exe: str, extra: list[str], env: dict) -> dict | None:
    """Versions the build resolves today, from the effective POM: {(g, a): v} and {(plugin_a, g, a): v} for plugin deps."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "effective.xml"
        code, _ = _effective_pom(root, exe, extra, env, out)
        text = read(out) if out.exists() else None
    if code != 0 or not text:
        return None
    deps, plugin_deps = {}, {}
    plugin_spans = []
    for pm in re.finditer(r"<plugin>(.*?)</plugin>", text, re.S):
        body = pm.group(1)
        pa = _first_tag(re.sub(r"<(dependencies|executions|configuration)>.*?</\1>", "", body, flags=re.S), "artifactId")
        plugin_spans.append(pm.span())
        for d in re.finditer(r"<dependency>(.*?)</dependency>", body, re.S):
            g, a, v = (_first_tag(d.group(1), t) for t in ("groupId", "artifactId", "version"))
            if g and a and v:
                plugin_deps.setdefault((pa, g, a), v)
    for d in re.finditer(r"<dependency>(.*?)</dependency>", text, re.S):
        if any(x <= d.start() < y for x, y in plugin_spans):
            continue
        g, a, v = (_first_tag(d.group(1), t) for t in ("groupId", "artifactId", "version"))
        if g and a and v:
            deps.setdefault((g, a), v)
    return {"deps": deps, "plugin_deps": plugin_deps}


_MISSING_RX = re.compile(r"'(?:build\.plugins\.plugin\[([\w.\-]+):([\w.\-]+)\]\.)?(?:dependencyManagement\.)?dependencies\.dependency\.version' "
                         r"for ([\w.\-]+):([\w.\-]+):\w+ is missing\.(?: @ line (\d+))?")


# successors of artifacts a newer Boot line stopped managing (shown with the pin)
UNMANAGED_SUCCESSORS = {
    ("org.springframework.retry", "spring-retry"): "Spring Framework 7 has retry built in (@Retryable/@EnableResilientMethods in "
                                                   "org.springframework.resilience, RetryTemplate in org.springframework.core.retry)",
}


def fill_management_gaps(root: Path, before: dict, exe: str, extra: list[str], env: dict,
                         new_bom: str = "the new parent/BOM", old_bom: str = "the old company parent/BOM",
                         target: str = "Boot 3 / Jakarta") -> tuple[list[str], list[str]]:
    """After a parent/BOM upgrade (company parent/BOM, or Boot itself on the Boot 4 stages): versions the old one managed but
    the new one does not are pinned (previous version) where they are used, so Maven can read the build again. Each pin
    is reported. Boot's own artifacts are never pinned (a Boot module of another line breaks the app)."""
    changes, todo = [], []
    for _ in range(3):
        with tempfile.TemporaryDirectory() as tmp:
            code, out = _effective_pom(root, exe, extra, env, Path(tmp) / "e.xml")
        if code == 0:
            break
        fixed = 0
        project_file = None
        for line in out.splitlines():
            pm = re.search(r"The project \S+ \((.+?pom\.xml)\) has \d+ error", line)
            if pm:
                project_file = Path(pm.group(1))
                continue
            m = _MISSING_RX.search(line)
            if not m or not project_file or not project_file.exists():
                continue
            plugin_a, g, a, lineno = m.group(2), m.group(3), m.group(4), m.group(5)
            if g == "org.springframework.boot":
                todo.append(f"{rel(project_file, root)}: {g}:{a} does not exist in {new_bom} - remove it or use its replacement")
                continue
            v = (before["plugin_deps"].get((plugin_a, g, a)) if plugin_a else None) or before["deps"].get((g, a))
            if not v and plugin_a:
                v = next((ver for (pa, gg, aa), ver in before["plugin_deps"].items() if (gg, aa) == (g, a)), None)
            if not v:
                todo.append(f"{rel(project_file, root)}: {g}:{a} lost its managed version with {new_bom} and no previous version is known - set one")
                continue
            t = read(project_file) or ""
            new = _pin_version(t, g, a, v, plugin_a, int(lineno) if lineno else None)
            if write_if_changed(project_file, t, new):
                fixed += 1
                where = f" (dependency of plugin {plugin_a})" if plugin_a else ""
                changes.append(f"{rel(project_file, root)}: pinned {g}:{a}:{v}{where} - {new_bom} no longer manages it")
                succ = UNMANAGED_SUCCESSORS.get((g, a))
                todo.append(f"`{g}:{a}` was managed by {old_bom} but not by {new_bom}; pinned the previous version {v} "
                            f"in {rel(project_file, root)}. Check that this version works with {target} (or move to its successor"
                            + (f": {succ})." if succ else ")."))
        if not fixed:
            break
    return changes, list(dict.fromkeys(todo))


def _pin_version(text: str, g: str, a: str, v: str, plugin_a: str | None, lineno: int | None) -> str:
    def add(block: str) -> str:
        m = re.search(r"([ \t]*)<artifactId>" + re.escape(a) + r"</artifactId>", block)
        ind = m.group(1) if m else ""
        sep = "\n" + ind if "\n" in block[:m.start() if m else 0] else ""
        return re.sub(r"(<artifactId>" + re.escape(a) + r"</artifactId>)", lambda x: x.group(1) + (sep or "") + f"<version>{v}</version>", block, count=1)
    candidates = []
    for m in re.finditer(r"<dependency>((?:(?!<dependency>).)*?)</dependency>", text, re.S):
        b = m.group(1)
        if _first_tag(b, "groupId") == g and _first_tag(b, "artifactId") == a and not _first_tag(b.split("<exclusions>")[0], "version"):
            in_plugin = any(pm.start() < m.start() < pm.end() for pm in re.finditer(r"<plugin>.*?</plugin>", text, re.S))
            if bool(plugin_a) == in_plugin:
                candidates.append(m)
    if not candidates:
        return text
    if lineno:
        offs = sum(len(l) + 1 for l in text.split("\n")[:lineno - 1])
        candidates.sort(key=lambda m: abs(m.start() - offs))
    m = candidates[0]
    return text[:m.start()] + add(m.group(0)) + text[m.end():]


def stage_boot_version(root: Path, builder, env: dict) -> str | None:
    """The Boot version the build now uses: from the POM, else through the company parent (Maven)."""
    v = detect_build(root)["boot_version"]
    if not (v and not v.startswith("${")):
        v = effective_boot_version(root, builder.exe, builder.extra, env) if builder.tool == "maven" else None
    if v and builder.tool == "maven":
        repo = MavenRepo(root, builder.exe, builder.extra, env, builder.log_dir)
        if not repo.path("org.springframework.boot", "spring-boot-dependencies", v, "pom").exists():
            repo.resolve([("org.springframework.boot", "spring-boot-dependencies", v, "pom")], "boot-bom")
    return v


def apply_plan_safely(root: Path, plan: dict, line: str, exe: str, extra: list[str], env: dict) -> tuple[list[str], list[str]]:
    """apply_dependency_plan, plus: versions the old parent/BOM managed but the new one does not are pinned."""
    moves = [d for d in plan.get("dependencies", []) if d.get("kind") in ("parent", "bom") and d.get("upgrades", {}).get(line)]
    before = managed_versions(root, exe, extra, env) if moves and (root / "pom.xml").exists() else None
    changes = apply_dependency_plan(root, plan, line)
    todo = []
    if before is not None and changes:
        c, t = fill_management_gaps(root, before, exe, extra, env)
        changes += c
        todo += t
    return changes, todo


def effective_boot_version(root: Path, exe: str, extra: list[str], env: dict) -> str | None:
    """Boot version when it comes through a company parent/BOM: the resolved org.springframework.boot:spring-boot."""
    # relative outputFile = one file per module (a single absolute file would be overwritten by every module);
    # -fae: in a multi-module build, modules depending on unbuilt siblings fail here, the others still answer
    name = "target/spring-migrate-boot.txt"
    with tempfile.TemporaryDirectory() as tmp:
        run([exe, "-B", "-ntp", "-fae", f"{DEP_PLUGIN}:list", "-DincludeGroupIds=org.springframework.boot",
             "-DincludeArtifactIds=spring-boot", f"-DoutputFile={name}", "-DexcludeTransitive=false"] + extra,
            root, Path(tmp) / "boot-version.log", env, label="Spring Boot version through the parent/BOMs")
    found = []
    for f in module_outputs(root, name):
        m = re.search(r"org\.springframework\.boot:spring-boot:jar:([\w.\-]+)", read(f) or "")
        if m:
            found.append(m.group(1))
        f.unlink()
    return max(found, key=vtuple) if found else None


# --------------------------------------------------------------------------- #
# Process / git helpers
# --------------------------------------------------------------------------- #
class MigrationError(Exception):
    pass


def say(msg: str):
    _STALL["last"] = time.time()
    print(msg, flush=True)


LIVE_OUTPUT = False             # --live: the running build's output on the console too (indented with "| ")
_RUN_T0 = time.time()


def progress_bar(done: int, total: int, width: int = 20) -> str:
    """[#######.............] - ASCII, so a Windows console or a redirected cp1252 stream can print it."""
    filled = round(width * done / total) if total else width
    return "[" + "#" * filled + "." * (width - filled) + "]"


def step(what: str, log: Path | None = None):
    """The step that starts now: "  > what - log: path". The dashboard shows it as the current step and follows the log."""
    say(f"  > {what}" + (f" - log: {log}" if log else ""))


# A fix that fails on code it did not expect (a construct it misreads, a .java file that is a template or a test
# fixture) must not end a migration that has run for an hour: the error goes with its stack into logs/fixer-errors.log,
# the report lists it under TODO, and the migration goes on without that fix. The tests set STRICT_FIXERS to see it.
STRICT_FIXERS = False
FIXER_ERRORS: list[str] = []
_FIXER_PREFIXES = ("fix_", "cm_", "openjpa_", "report_", "migrate_")


def _fixer_failed(name: str, root, e: Exception) -> str:
    import traceback
    tb, where, path = e.__traceback__, "?", None
    while tb is not None:                       # innermost frame, and the file the fix was working on (its `p`)
        f = tb.tb_frame
        if isinstance(f.f_locals.get("p"), Path):
            path = f.f_locals["p"]
        where = f"{f.f_code.co_name}:{tb.tb_lineno}"
        tb = tb.tb_next
    on = f" at {rel(path, root) if isinstance(root, Path) else path}" if path else ""
    msg = (f"internal error: {name} stopped{on} ({type(e).__name__}: {str(e)[:120]} in {where}) - the rest of this "
           f"fix was skipped; check by hand what it covers, and please report it with logs/fixer-errors.log")
    stack = "".join(traceback.format_exception(type(e), e, e.__traceback__))
    log_dir = _STALL.get("dir")
    if log_dir is not None:
        with (log_dir / "fixer-errors.log").open("a", encoding="utf-8") as fh:
            fh.write(f"== {dt.datetime.now():%H:%M:%S} {name}{on}\n{stack}\n")
    else:
        print(stack, file=sys.stderr)
    say(f"[warn] {msg}")
    FIXER_ERRORS.append(msg)
    return msg


def _isolated(fn, pair: bool):
    import functools

    @functools.wraps(fn)
    def run_isolated(*args, **kw):
        try:
            return fn(*args, **kw)
        except MigrationError:
            raise
        except Exception as e:                  # not KeyboardInterrupt / SystemExit
            if STRICT_FIXERS:
                raise
            msg = _fixer_failed(fn.__name__, args[0] if args else None, e)
            return ([], [msg]) if pair else []
    return run_isolated


def _isolate_fixer_errors():
    """Wrap every fix (fix_*, cm_*, openjpa_*, ... returning (changes, todo) or changes) in _isolated."""
    g = globals()
    for name, fn in list(g.items()):
        if name.startswith(_FIXER_PREFIXES) and callable(fn) and getattr(fn, "__module__", None) == __name__ \
                and not hasattr(fn, "__wrapped__"):
            ret = str((getattr(fn, "__annotations__", None) or {}).get("return"))
            if ret in ("tuple[list[str], list[str]]", "list[str]"):
                g[name] = _isolated(fn, ret.startswith("tuple"))


# The tool's own steps (the code changes between the builds) print what they changed when they finish. While one takes
# long, a progress line names the function it is in; faulthandler writes the Python stacks into the report's logs when
# a step stalls - also while a regular expression holds the interpreter lock, when no Python thread can print.
PY_STALL = 10 * 60
_STALL: dict = {"file": None, "last": time.time(), "dir": None}


def _stall_watch(on: bool):
    """Arm (again) or pause - while an external command runs - the dump of the Python stacks after PY_STALL seconds."""
    fh = _STALL["file"]
    if fh is None:
        return
    import faulthandler
    faulthandler.cancel_dump_traceback_later()
    if on:
        faulthandler.dump_traceback_later(PY_STALL, repeat=True, file=fh)


def _stack_where(frame) -> str:
    """The tool's functions on a stack, outermost first, without the command entry points."""
    names = []
    while frame is not None:
        if frame.f_code.co_filename == __file__ and frame.f_code.co_name not in ("main", "<module>") \
                and not frame.f_code.co_name.startswith("cmd_"):
            names.append(f"{frame.f_code.co_name}:{frame.f_lineno}" if not names else frame.f_code.co_name)
        frame = frame.f_back
    return " < ".join(names[:4]) if names else "?"


def _progress_thread():
    import threading
    main_id = threading.main_thread().ident
    while True:
        time.sleep(15)
        quiet = time.time() - _STALL["last"]
        if _RUNNING or quiet < HEARTBEAT:       # a running build reports itself
            continue
        frames = getattr(sys, "_current_frames", dict)()
        say(f"    ... working for {_minutes(quiet)} on: {_stack_where(frames.get(main_id))}")


def start_stall_diagnostics(log_dir: Path):
    """Progress lines for long Python steps; Python stacks into log_dir/python-stall-stacks.log when a step stalls."""
    import threading
    _STALL["dir"] = log_dir
    if _STALL["file"] is None:
        log_dir.mkdir(parents=True, exist_ok=True)
        _STALL["file"] = (log_dir / "python-stall-stacks.log").open("w", encoding="utf-8")   # faulthandler writes to its fd
        threading.Thread(target=_progress_thread, daemon=True, name="spring-migrate-progress").start()
    _stall_watch(True)


def build_env(java_home: str | None) -> dict:
    env = os.environ.copy()
    if java_home:
        env["JAVA_HOME"] = java_home
        env["PATH"] = str(Path(java_home) / "bin") + os.pathsep + env["PATH"]
    return env


# Builds run with their output in a log file. While one runs, a progress line every HEARTBEAT seconds says how long it
# has run and what it did last (module, test class, download). A build that writes nothing for IDLE_TIMEOUT seconds is
# treated as hung (a test waiting on a lock, a socket or a database; a download without read timeout): the JVMs print
# their thread dumps into the log, the process tree is stopped and the step fails with TIMEOUT_EXIT.
IDLE_TIMEOUT = 30 * 60          # --idle-timeout (minutes, 0 = never)
# Silent is not always hung: OpenRewrite prints nothing while it applies the recipes, which takes long on a large
# project. A command that has been silent for the idle limit but keeps the CPU busy (a quarter of a core, measured over
# IDLE_CPU_WINDOW seconds) gets up to IDLE_BUSY_FACTOR times the limit; one that waits (a lock, a socket) is stopped.
IDLE_CPU_WINDOW = 60
IDLE_BUSY_FACTOR = 3
# A JVM short of heap computes without printing too: nearly all its time goes to garbage collection, so it hardly gets on
# (hours for minutes of work, often an OutOfMemoryError at the end). Once a command has been silent for GC_CHECK_AFTER
# seconds, its JVMs are read with the JDK's jstat every GC_WINDOW seconds; one that spent GC_STARVING of a window
# collecting garbage with its old generation GC_FULL percent full is stopped as out of memory (the OpenRewrite step
# is then run again with more heap).
GC_CHECK_AFTER = 120
GC_WINDOW = 60
GC_STARVING = 0.85
GC_FULL = 90
SMOKE_IDLE_TIMEOUT = 10 * 60    # the context smoke test: a context that prints nothing for 10 minutes is not starting
BUILD_TIMEOUT = 0               # --build-timeout (minutes, 0 = no limit)
HEARTBEAT = 5 * 60
TIMEOUT_EXIT = 124
_ACTIVITY_RX = re.compile(r"\[INFO\] Building [^\s]|\bRunning [\w.$]+\s*$|Tests run:|--- [\w.:-]+ |Download(?:ing|ed) from|"
                          r"> Task :|Compiling \d+|Running recipe|Parsing |Resolving |Changes have been made|BUILD (?:SUCCESS|FAILURE)")
_RUNNING: dict = {}             # the command running now (for progress lines and the message on Ctrl+C)


def _minutes(secs: float) -> str:
    return f"{secs / 60:.0f} min" if secs >= 90 else f"{secs:.0f} s"


def _log_activity(log: Path, since: int = 0) -> str:
    """What the command printed last that says where it is (module, test class, download), else its last line."""
    try:
        with log.open("rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(since, size - 65536))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    lines = [l.strip() for l in lines if l.strip()]
    for l in reversed(lines):
        if _ACTIVITY_RX.search(l):
            return l[:160]
    return lines[-1][:160] if lines else ""


def _count_env_problems(log: Path, offset: int, hits: int, first: str) -> tuple[int, int, str]:
    """Connection errors (database, broker, host) in the log written since offset: tests that cannot reach their database
    keep a build busy for hours (every test class tries again) without ever going quiet."""
    try:
        with log.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return offset, hits, first
    for line in data.decode("utf-8", "replace").splitlines():
        if _ENV_PROBLEM_RX.search(line):
            hits += 1
            first = first or line.strip()
    return offset + len(data), hits, first


def _popen(cmd: list[str], cwd: Path, env: dict, out) -> "subprocess.Popen":
    """In a process group of its own (stopped as a whole), never reading the terminal: a prompt fails instead of waiting
    unseen behind the log file."""
    kw = dict(cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, **kw)


def _stop_tree(proc: "subprocess.Popen", dump: bool = False):
    """Stop the command and everything it started (forked test JVMs, npm). dump: JVMs print all thread stacks on SIGQUIT
    first - Maven's into the log, forked test JVMs' into surefire's .dumpstream files."""
    if os.name == "nt":
        if proc.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL, capture_output=True)
    else:
        import signal
        sigs = ([signal.SIGQUIT] if dump and proc.poll() is None else []) + [signal.SIGTERM, signal.SIGKILL]
        for sig in sigs:
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                break                   # the group is gone
            try:
                proc.wait(timeout=5 if sig != signal.SIGTERM else 20)
            except subprocess.TimeoutExpired:
                pass
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass


def _ps_seconds(t: str) -> float:
    """ps cputime ([[dd-]hh:]mm:ss[.ss]) in seconds."""
    days, _, t = t.rpartition("-")
    secs = 0.0
    for part in t.split(":"):
        secs = secs * 60 + float(part)
    return secs + (int(days) * 86400 if days else 0)


def _tree_processes(proc: "subprocess.Popen") -> "list[tuple[int, str, float]] | None":
    """(pid, program name, CPU seconds used so far) of the command and the processes it started; None when it cannot be
    told. The CPU time tells a build that computes without printing (OpenRewrite applying recipes to a large project)
    from one that waits; the names find its JVMs."""
    try:
        if sys.platform.startswith("linux"):
            found = []
            tck = os.sysconf("SC_CLK_TCK")
            for d in os.listdir("/proc"):
                if not d.isdigit():
                    continue
                try:
                    with open(f"/proc/{d}/stat", "rb") as f:
                        st = f.read().decode("ascii", "replace")
                except OSError:
                    continue
                fields = st[st.rfind(")") + 2:].split()
                if len(fields) > 14 and int(fields[2]) == proc.pid:     # its process group (_popen: a session of its own)
                    found.append((int(d), st[st.find("(") + 1:st.rfind(")")],
                                  sum(int(x) for x in fields[11:15]) / tck))   # utime, stime, cutime, cstime
            return found
        if os.name == "posix":
            out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,time=,comm="], capture_output=True, text=True, timeout=30,
                                 stdin=subprocess.DEVNULL).stdout
            return [(int(f[0]), Path(f[3]).name, _ps_seconds(f[2])) for f in (line.split(None, 3) for line in out.splitlines())
                    if len(f) == 4 and f[0].isdigit() and f[1] == str(proc.pid)]
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId) "
                              "$($_.UserModeTime + $_.KernelModeTime) $($_.Name)\" }"],
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout
        kids: dict = {}
        info: dict = {}
        for line in out.splitlines():
            f = line.split(None, 3)
            if len(f) >= 3 and all(x.isdigit() for x in f[:3]):
                kids.setdefault(int(f[1]), []).append(int(f[0]))
                info[int(f[0])] = (f[3].strip() if len(f) > 3 else "", int(f[2]) / 1e7)     # 100 ns units
        if proc.pid not in info:
            return None
        found, todo, seen = [], [proc.pid], set()
        while todo:
            pid = todo.pop()
            if pid not in seen:
                seen.add(pid)
                if pid in info:
                    found.append((pid, *info[pid]))
                todo += kids.get(pid, [])
        return found
    except Exception:
        return None


def _tree_cpu_seconds(proc: "subprocess.Popen") -> "float | None":
    """CPU seconds the command and the processes it started have used so far (None when it cannot be told)."""
    found = _tree_processes(proc)
    return None if found is None else sum(cpu for _, _, cpu in found)


def _jstat(env: dict) -> str:
    """The JDK's jstat next to the java the build runs with ("" when there is none: a JRE, no JAVA_HOME)."""
    home = env.get("JAVA_HOME")
    for name in (("jstat.exe", "jstat") if os.name == "nt" else ("jstat",)):
        if home and (Path(home) / "bin" / name).is_file():
            return str(Path(home) / "bin" / name)
    return shutil.which("jstat", path=env.get("PATH")) or ""


def _gc_state(jstat: str, pid: int) -> "tuple[float, float] | None":
    """(seconds the JVM has spent collecting garbage, old generation use in percent), read with jstat (from the JVM's
    performance counters, nothing is attached); None when it cannot be read."""
    try:
        out = subprocess.run([jstat, "-gcutil", str(pid)], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [l.split() for l in out.splitlines() if l.strip()]
    for head, vals in zip(rows, rows[1:]):
        if "GCT" in head and "O" in head and len(vals) == len(head):
            row = dict(zip(head, vals))
            try:                                            # a German locale prints 98,83
                return float(row["GCT"].replace(",", ".")), float(row["O"].replace(",", "."))
            except ValueError:
                return None
    return None


class _LiveTail:
    """--live: prints what a build appends to its log, line by line, indented."""
    def __init__(self, log: Path, offset: int):
        self.log, self.offset, self.rest = log, offset, b""

    def show(self, final: bool = False):
        try:
            with self.log.open("rb") as fh:
                fh.seek(self.offset)
                data = fh.read(4 << 20)
        except OSError:
            return
        self.offset += len(data)
        data = self.rest + data
        lines = data.split(b"\n")
        self.rest = b"" if final else lines.pop()
        out = "".join(f"    | {l.decode('utf-8', 'replace').rstrip()}\n" for l in lines if l.strip())
        if out:
            sys.stdout.write(out)
            sys.stdout.flush()
            _STALL["last"] = time.time()


def _starving_jvm(proc: "subprocess.Popen", env: dict, seen: dict, now: float) -> "str | None":
    """Why the command is stopped when one of its JVMs is out of memory (GC_STARVING), else None. seen keeps the jstat
    path and each JVM's last reading."""
    if "jstat" not in seen:
        seen["jstat"] = _jstat(env)
    if not seen["jstat"]:
        return None
    for pid, name, _ in _tree_processes(proc) or []:
        if not re.fullmatch(r"javaw?(?:\.exe)?", name, re.I):
            continue
        st = _gc_state(seen["jstat"], pid)
        if st is None:
            continue
        last, seen[pid] = seen.get(pid), (now, *st)
        if last and now > last[0] and st[0] - last[1] >= GC_STARVING * (now - last[0]) and st[1] >= GC_FULL:
            return (f"out of memory - its JVM spent {min(1.0, (st[0] - last[1]) / (now - last[0])):.0%} of the last "
                    f"{_minutes(now - last[0])} collecting garbage, with the heap {st[1]:.0f}% full")
    return None


def _append_thread_dumps(cwd: Path, log: Path, since: float):
    """Forked test JVMs write their thread dumps into surefire/failsafe .dumpstream files: copy them into the log, where
    they show which test waited on what."""
    found = []
    for bf in build_files(cwd):
        for d in ("surefire-reports", "failsafe-reports"):
            rep = bf.parent / "target" / d
            if rep.is_dir():
                found += [f for f in rep.glob("*.dumpstream") if f.stat().st_mtime >= since]
    with log.open("a", encoding="utf-8") as fh:
        for f in found[:4]:
            lines = (read(f) or "").splitlines()
            fh.write(f"\n[spring-migrate] thread dump of a forked test JVM ({f}):\n" + "\n".join(lines[:600]) + "\n")


def run(cmd: list[str], cwd: Path, log: Path, env: dict, idle: int | None = None, limit: int | None = None,
        label: str | None = None) -> int:
    """Run cmd with its output appended to log; progress lines while it runs; stopped when it writes nothing for
    `idle` seconds (default IDLE_TIMEOUT) or runs longer than `limit` (default BUILD_TIMEOUT), then TIMEOUT_EXIT."""
    idle = IDLE_TIMEOUT if idle is None else idle
    limit = BUILD_TIMEOUT if limit is None else limit
    log.parent.mkdir(parents=True, exist_ok=True)
    fs_changed()
    with log.open("ab") as fh:
        fh.write(f"\n$ {' '.join(shlex.quote(c) for c in cmd)}\n".encode())
        fh.flush()
        start_size = fh.tell()
        try:
            proc = _popen(cmd, cwd, env, fh)
        except FileNotFoundError as e:
            raise MigrationError(f"Command not found: {cmd[0]} ({e})")
        t0 = last_growth = last_beat = time.time()
        size = start_size
        what = label or " ".join(Path(cmd[0]).name.split()[:1] + [c for c in cmd[1:] if not c.startswith("-")][:3])
        if label:
            step(label, log)
        _RUNNING.update(cmd=what, log=log, start=t0, offset=start_size)
        live = _LiveTail(log, start_size) if LIVE_OUTPUT else None
        _stall_watch(False)
        reason = None
        scanned, env_hits, first_env, env_warned = start_size, 0, "", False
        cpu_probe, busy_said = None, False
        gc_seen, gc_at = {}, 0.0
        try:
            while True:
                try:
                    code = proc.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                now = time.time()
                try:
                    cur = os.fstat(fh.fileno()).st_size     # through the handle the build writes to (exact on Windows too)
                except OSError:
                    cur = size
                if cur != size:
                    size, last_growth, cpu_probe, busy_said = cur, now, None, False
                    if live:
                        live.show()
                    gc_seen = {k: v for k, v in gc_seen.items() if k == "jstat"}
                if now - last_growth >= GC_CHECK_AFTER and now - gc_at >= GC_WINDOW:
                    gc_at = now
                    reason = _starving_jvm(proc, env, gc_seen, now)
                if not reason and idle and now - last_growth > idle:
                    if cpu_probe is None:
                        cpu = _tree_cpu_seconds(proc)
                        cpu_probe = (now, cpu)
                        if cpu is None:
                            reason = f"no output for {_minutes(now - last_growth)} - it looks hung (--idle-timeout to change)"
                    elif now - cpu_probe[0] >= IDLE_CPU_WINDOW:
                        cpu = _tree_cpu_seconds(proc)
                        busy = cpu is not None and cpu - cpu_probe[1] >= 0.25 * (now - cpu_probe[0])
                        if busy and now - last_growth <= idle * IDLE_BUSY_FACTOR:
                            if not busy_said:
                                busy_said = True
                                say(f"    ... {what}: no output for {_minutes(now - last_growth)}, but it keeps computing - "
                                    f"waiting (at most {_minutes(idle * IDLE_BUSY_FACTOR)} without output)")
                            cpu_probe = (now, cpu)
                        elif busy:
                            reason = (f"no output for {_minutes(now - last_growth)} although it kept computing - an endless "
                                      f"loop? (--idle-timeout to change)")
                        else:
                            reason = (f"no output for {_minutes(now - last_growth)} and no CPU use - it waits for something "
                                      f"(--idle-timeout to change)")
                if not reason and limit and now - t0 > limit:
                    reason = f"still running after {_minutes(now - t0)} (--build-timeout)"
                if reason:
                    _stop_tree(proc, dump=True)
                    code = TIMEOUT_EXIT
                    break
                if now - last_beat >= HEARTBEAT:
                    last_beat = now
                    quiet = f", no output for {_minutes(now - last_growth)}" if now - last_growth >= 120 else ""
                    say(f"    ... {what}: {_minutes(now - t0)}{quiet} | {_log_activity(log, start_size) or 'started'}")
                    scanned, env_hits, first_env = _count_env_problems(log, scanned, env_hits, first_env)
                    if env_hits >= 10 and not env_warned:
                        env_warned = True
                        say(f"    ! {env_hits} connection errors so far ({first_env[:110]}): the tests cannot reach a database "
                            f"or service from here - this build will fail on them. Make it reachable (VPN?) or stop with Ctrl+C")
        except BaseException as e:
            _stop_tree(proc)            # Ctrl+C: the build is in its own process group and would keep running
            if isinstance(e, KeyboardInterrupt):
                say(f"\n    interrupted while {what} ran for {_minutes(time.time() - t0)} (last output "
                    f"{_minutes(time.time() - last_growth)} before): {_log_activity(log, start_size) or '-'}\n    log: {log}")
            raise
        finally:
            if live:
                live.show(final=True)
            _RUNNING.clear()
            _stall_watch(True)
            fs_changed()
    if reason:
        last = _log_activity(log, start_size)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[spring-migrate] STOPPED: {reason}. Thread dumps of the JVMs are above (and below for forked test "
                     f"JVMs). Last activity: {last}\n")
        _append_thread_dumps(cwd, log, t0)
        say(f"    STOPPED {what} after {_minutes(time.time() - t0)}: {reason}")
        if last:
            say(f"    last activity: {last}")
        say(f"    thread dumps and output: {log}")
    elif time.time() - t0 >= HEARTBEAT:
        say(f"    ... {what}: finished after {_minutes(time.time() - t0)} (exit {code})")
    return code


# frontend-maven-plugin's own skip switches (npm/yarn/pnpm/bun, node install, task runners)
FRONTEND_SKIP = ["-Dskip.installnodenpm", "-Dskip.installnodecorepack", "-Dskip.installnodeyarn", "-Dskip.installnodepnpm", "-Dskip.installyarn", "-Dskip.installbun",
                 "-Dskip.npm", "-Dskip.npx", "-Dskip.yarn", "-Dskip.pnpm", "-Dskip.bun", "-Dskip.corepack", "-Dskip.bower",
                 "-Dskip.grunt", "-Dskip.gulp", "-Dskip.jspm", "-Dskip.karma", "-Dskip.webpack", "-Dskip.ember"]
# Quality gates that are bound early in many builds. The OpenRewrite step only needs compiled code, and the tool's own
# pre-step edits are formatted just before the stage commit, so a format/style check there would fail for nothing.
# The build gates after each stage keep all of them.
QUALITY_SKIP = ["-Dspotless.check.skip=true", "-Dcheckstyle.skip=true", "-Dpmd.skip=true", "-Dcpd.skip=true", "-Dspotbugs.skip=true",
                "-Dfmt.skip=true", "-Dformatter.skip=true", "-Dimpsort.skip=true", "-Dlicense.skip=true", "-Denforcer.skip=true",
                "-Dsortpom.skip=true", "-Djacoco.skip=true"]
# Lines that explain a failure better than Maven's generic "[ERROR] Failed to execute goal ..."
CAUSE_RX = re.compile(r"\[spring-migrate\] STOPPED|OutOfMemoryError|GC overhead limit exceeded|NoClassDefFoundError: javax/|Fatal error compiling|Checkstyle violation|\.java:\[?\d+[,:]\d+\]?:? .*\[\w+\]\s*$|\(\w+\) \w+: |spotless|npm (?:ERR!|error)|yarn error|ERR_PNPM|\[ERROR\] .*\.(?:java|kt):\[|cannot find symbol|Tests run:.*(?:Failures: [1-9]|Errors: [1-9])|"
                      r"<<< (?:FAILURE|ERROR)!|Caused by:|Could not resolve dependencies|Non-resolvable|What went wrong", re.I)


def show_errors(log: Path, limit: int = 10):
    """Print the lines that explain a failure (npm errors, compiler errors, failed tests) before Maven's generic ones."""
    try:
        all_lines = log.read_text(errors="replace").splitlines()
    except OSError:
        return
    causes = [l for l in all_lines if CAUSE_RX.search(l)]
    generic = [l for l in all_lines if ("ERROR" in l or "FAILURE" in l) and l not in causes and "Re-run Maven" not in l
               and "full stack trace" not in l and "please read the following" not in l and "cwiki.apache.org" not in l and l.strip() != "[ERROR]"]
    for l in (causes[:limit - 2] + generic[:max(2, limit - len(causes))])[:limit]:
        say(f"    {l.strip()[:220]}")
    if any(re.search(r"Fatal error compiling.*NoClassDefFoundError: javax/", l) for l in all_lines):
        say("    hint: an annotation processor (or compiler plugin) is still built for javax - check <annotationProcessorPaths> and "
            "maven-processor-plugin dependencies for Boot 2-era versions (company processors: see the dependency plan)")
    if any(_OOM_RX.search(l) for l in all_lines):
        say("    hint: the build JVM ran out of memory (OpenRewrite holds the whole project in memory) - give Maven more heap, "
            "e.g. MAVEN_OPTS=\"-Xmx8g\" (as much as the machine can spare; close other programs), and re-run; the "
            "migration continues with this stage. Forked test JVMs take their heap from surefire's argLine instead")
    elif any("[spring-migrate] STOPPED" in l for l in all_lines):
        say("    hint: the log ends with the JVMs' thread dumps - the stack of the waiting thread shows what it waited for "
            "(a test, a database, a download). If the step was only slow, raise --idle-timeout; OpenRewrite on a large "
            "project that is short of memory also goes quiet (give Maven more heap, e.g. MAVEN_OPTS=\"-Xmx6g\")")
    if any(re.search(r"npm (?:ERR!|error)|frontend-maven-plugin", l) for l in all_lines):
        say("    hint: a frontend build (frontend-maven-plugin) failed. OpenRewrite does not need it - if npm cannot work in this "
            "environment, re-run with --skip-frontend")
    say(f"    (full log: {log})")


DOWNLOAD_FAIL_RX = re.compile(r"Failed to download|Unable to download|Could not (?:resolve|transfer)|Could not GET|status code: ?(?:401|403|429)|429 Too Many|Connection (?:reset|refused)", re.I)


def rewrite_had_download_failures(log: Path) -> list[str]:
    """OpenRewrite exits 0 even when it could not fetch artifacts and therefore skipped edits. Treat that as failure."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return []
    # only look at the output of the most recent invocation
    last = text.rsplit("\n$ ", 1)[-1]
    hits = [l.strip() for l in last.splitlines() if DOWNLOAD_FAIL_RX.search(l)]
    real = []
    for l in hits:
        m = re.search(r"Failed to download ([\w.\-]+):([\w.\-]+):([\w.\-]+)", l)
        if m:
            known = central_versions(m.group(1), m.group(2))
            # a version that does not exist (often produced by a recipe, e.g. a property bump on a renamed artifact) is
            # not a network problem; only versions that exist but could not be fetched mean skipped edits
            if known and m.group(3) not in known:
                continue
        real.append(l[:200])
    return real[:5]


_OOM_RX = re.compile(r"OutOfMemoryError|GC overhead limit exceeded|Java heap space|\[spring-migrate\] STOPPED: out of memory")


def ran_out_of_memory(log: Path) -> bool:
    """The last command in the log ran out of heap (an OutOfMemoryError, or stopped as starving: _starving_jvm)."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return False
    return bool(_OOM_RX.search(text.rsplit("\n$ ", 1)[-1]))


def _physical_memory() -> int:
    """Bytes of physical memory (0 when it cannot be told)."""
    try:
        if os.name == "nt":
            import ctypes

            class _Status(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + \
                           [(n, ctypes.c_ulonglong) for n in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                                                              "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]
            st = _Status()
            st.dwLength = ctypes.sizeof(_Status)
            return int(st.ullTotalPhys) if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) else 0
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=10,
                                 stdin=subprocess.DEVNULL).stdout.strip()
            return int(out) if out.isdigit() else 0
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        for limit in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):   # a container's limit
            try:
                text = Path(limit).read_text().strip()
            except OSError:
                continue
            if text.isdigit():
                memory = min(memory, int(text))
        return memory
    except Exception:
        return 0


def raise_maven_heap(root: Path, env: dict, memory: int | None = None) -> str | None:
    """After Maven's JVM ran out of heap: -Xmx of 60% of the physical memory in MAVEN_OPTS (the mvn script puts MAVEN_OPTS
    after .mvn/jvm.config, so it wins), for this and all later builds of the run. Returns "old -> new" or None when that
    would not be clearly more than the JVM had (its default is a quarter of the memory)."""
    memory = memory if memory is not None else _physical_memory()
    if memory <= 0:
        return None
    units = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
    opts = (read(root / ".mvn" / "jvm.config") or "") + " " + env.get("MAVEN_OPTS", "")
    xmx = re.findall(r"-Xmx(\d+)([kKmMgGtT]?)(?!\S)", opts)
    had = int(xmx[-1][0]) * units[xmx[-1][1].lower()] if xmx else memory // 4
    new = int(memory * 0.6) >> 30 << 30                     # whole GB
    if new < had * 1.25:
        return None
    env["MAVEN_OPTS"] = (env.get("MAVEN_OPTS", "") + f" -Xmx{new >> 30}g").strip()
    return f"{had / (1 << 30):.1f} GB -> {new >> 30} GB"


GIT_TIMEOUT = 30 * 60


_GIT_READ_ONLY = {"show", "log", "rev-parse", "ls-tree", "ls-files", "grep", "diff", "cat-file", "status", "describe",
                  "rev-list", "merge-base", "show-ref", "for-each-ref", "blame", "shortlog", "name-rev"}


def git_run(root: Path, *args: str) -> "subprocess.CompletedProcess":
    """git without a terminal (a credential or passphrase prompt fails instead of waiting unseen). The tool's checkpoint
    commits skip commit hooks (lint-staged, pre-commit: slow, or fail on generated messages) and signing (a GPG/SSH
    passphrase prompt would wait forever) - sign or squash the migration branch afterwards as usual."""
    pre = ["-c", "commit.gpgsign=false"] if args and args[0] == "commit" else []
    post = ["--no-verify"] if args and args[0] == "commit" else []
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    sub = next((a for k, a in enumerate(args) if not a.startswith("-") and (k == 0 or args[k - 1] != "-c")), "")
    writes = sub not in _GIT_READ_ONLY
    if writes:
        fs_changed()
    try:
        return subprocess.run(["git", *pre, *args, *post], cwd=root, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL, env=env, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MigrationError(f"git {' '.join(args[:2])} did not finish within {GIT_TIMEOUT // 60} min")
    finally:
        if writes:
            fs_changed()


def git(root: Path, *args: str, check=True) -> str:
    r = git_run(root, *args)
    if check and r.returncode != 0:
        raise MigrationError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def migration_base(root: Path) -> str | None:
    """Commit the migration started from: parent of the first chore(migration) commit, else HEAD."""
    first = git(root, "log", "--reverse", "--format=%H", "--grep=^chore(migration)", check=False).split()
    if first:
        r = git(root, "rev-parse", "-q", "--verify", first[0] + "^", check=False).strip()
        if r:
            return r
    return git(root, "rev-parse", "HEAD", check=False).strip() or None


def java_major(env: dict) -> int | None:
    try:
        r = subprocess.run(["java", "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    except FileNotFoundError:
        return None
    m = re.search(r'version "(\d+)(?:\.(\d+))?', r.stderr)
    if not m:
        return None
    return int(m.group(2)) if m.group(1) == "1" else int(m.group(1))


# --------------------------------------------------------------------------- #
# Build-tool adapters
# --------------------------------------------------------------------------- #
class Builder:
    def __init__(self, root: Path, tool: str, env: dict, log_dir: Path, extra: list[str], plugin_version: str | None,
                 rewrite_extra: list[str] | None = None, skip_frontend: bool = False, rewrite_frontend: bool = False, no_fork: bool = False,
                 format_goal: str | None = None):
        self.root, self.tool, self.env, self.log_dir, self.extra = root, tool, env, log_dir, list(extra)
        self.plugin_version = plugin_version
        if skip_frontend and tool == "maven":
            self.extra += FRONTEND_SKIP
        # OpenRewrite's `run` goal first builds up to process-test-classes, which also runs frontend builds (npm install ...).
        # The recipes only need Java sources and dependencies, so skip those there unless asked not to.
        self.rewrite_extra = (([] if rewrite_frontend or skip_frontend or tool != "maven" else FRONTEND_SKIP)
                              + (QUALITY_SKIP if tool == "maven" else []) + list(rewrite_extra or []))
        self.no_fork = no_fork
        self.format_goal = format_goal if format_goal is not None else ("spotless:apply" if tool == "maven" else "spotlessApply")
        if tool == "maven":
            self.exe = str(root / "mvnw") if (root / "mvnw").exists() else "mvn"
        else:
            self.exe = str(root / "gradlew") if (root / "gradlew").exists() else "gradle"

    def rewrite(self, stage: str, recipes: list[str], artifacts: list[str], dry: bool) -> int:
        log = self.log_dir / f"{stage}-rewrite.log"
        if self.tool == "maven":
            plugin = "org.openrewrite.maven:rewrite-maven-plugin" + (f":{self.plugin_version}" if self.plugin_version else "")
            # runNoFork/dryRunNoFork: no build before rewriting (generated sources are then missing for type attribution)
            goal = f"{plugin}:{'dryRun' if dry else 'run'}{'NoFork' if self.no_fork else ''}"
            # clean first: code generators (wsimport, xjc, openapi) skip unchanged inputs and would leave javax-era output in target/
            cmd = [self.exe, "-B", "-ntp", "-U"] + ([] if self.no_fork else ["clean"]) + [goal,
                   f"-Drewrite.recipeArtifactCoordinates={','.join(artifacts)}",
                   f"-Drewrite.activeRecipes={','.join(recipes)}",
                   "-Drewrite.exportDatatables=false", "-Drewrite.failOnInvalidActiveRecipes=true"] + self.extra + self.rewrite_extra
            return run(cmd, self.root, log, self.env, label=f"OpenRewrite ({stage})")
        init = Path(tempfile.mkdtemp(prefix="spring-migrate-")) / "rewrite.init.gradle"
        deps = "\n".join(f'    rewrite("{a}")' for a in artifacts)
        active = "\n".join(f'    activeRecipe("{r}")' for r in recipes)
        init.write_text(f"""initscript {{
  repositories {{ gradlePluginPortal() }}
  dependencies {{ classpath("org.openrewrite:plugin:latest.release") }}
}}
rootProject {{
  plugins.apply(org.openrewrite.gradle.RewritePlugin)
  dependencies {{
{deps}
  }}
  rewrite {{
{active}
    setExportDatatables(false)
  }}
  afterEvaluate {{
    if (repositories.isEmpty()) {{ repositories {{ mavenCentral() }} }}
  }}
}}
""", encoding="utf-8")
        cmd = [self.exe, "--no-daemon", "--init-script", str(init), "rewriteDryRun" if dry else "rewriteRun"] + self.extra + self.rewrite_extra
        return run(cmd, self.root, log, self.env, label=f"OpenRewrite ({stage})")

    def classpath(self) -> list[str]:
        """Resolved runtime+test classpath (Maven only); empty if it cannot be resolved."""
        if self.tool != "maven":
            return []
        # compile: lets the reactor resolve sibling modules; one output file per module (relative path)
        run([self.exe, "-B", "-ntp", "-fae", "compile", f"{DEP_PLUGIN}:build-classpath", "-Dmdep.outputFile=target/spring-migrate-cp.txt",
             "-Dmdep.includeScope=runtime"] + self.extra, self.root, self.log_dir / "classpath.log", self.env,
            label="compile + runtime classpath")
        cp = []
        for f in module_outputs(self.root, "target/spring-migrate-cp.txt"):
            cp += [x for x in (read(f) or "").strip().split(os.pathsep) if x and x not in cp]
            f.unlink()
        return cp

    def test_classpath(self) -> list[str]:
        """Compile+test classpath of every module, also when the code does not compile (maven.main.skip: the compile
        phase runs without javac, so sibling modules still resolve through the reactor). Cached."""
        if getattr(self, "_test_cp", None) is not None:
            return self._test_cp
        self._test_cp = []
        if self.tool != "maven":
            return self._test_cp
        run([self.exe, "-B", "-ntp", "-fae", "compile", f"{DEP_PLUGIN}:build-classpath", "-Dmaven.main.skip=true",
             "-Dmdep.outputFile=target/spring-migrate-testcp.txt", "-Dmdep.includeScope=test"] + QUALITY_SKIP + FRONTEND_SKIP + self.extra,
            self.root, self.log_dir / "classpath.log", self.env, label="test classpath")
        for f in module_outputs(self.root, "target/spring-migrate-testcp.txt"):
            self._test_cp += [x for x in (read(f) or "").strip().split(os.pathsep) if x and x not in self._test_cp]
            f.unlink()
        return self._test_cp

    def format(self, stage: str, files: list[str]) -> list[str] | None:
        """Run the project's formatter (default: Spotless, as configured in the build) on the files a stage changed.
        Returns a note, or None when the project has no such formatter (then it is not tried again)."""
        if self.format_goal is None or not files:
            return []
        log = self.log_dir / f"{stage}-format.log"
        if self.tool == "maven":
            # Spotless matches spotlessFiles against absolute paths; limit it to the changed files
            patterns = ",".join(".*" + re.escape("/" + f) for f in files)
            cmd = [self.exe, "-B", "-ntp", self.format_goal] + (["-DspotlessFiles=" + patterns] if "spotless" in self.format_goal else [])
        else:
            cmd = [self.exe, "--no-daemon", self.format_goal]
        code = run(cmd + self.extra, self.root, log, self.env, label=f"formatting ({self.format_goal})")
        text = read(log) or ""
        if code != 0 and re.search(r"No plugin found for prefix|Task '\w+' not found|could not find task|NoPluginFoundForPrefix", text, re.I):
            self.format_goal = None
            return None
        if code != 0:
            return [f"formatter `{self.format_goal}` failed (exit {code}) - see {log}"]
        return [f"formatted {len(files)} changed file(s) with `{self.format_goal}`"]

    def verify(self, stage: str) -> int:
        log = self.log_dir / f"{stage}-build.log"
        # Ground truth: does the code compile and do the tests pass? clean: stale generated sources (javax output of
        # skipped code generators) must not look like code breakage. Enforcer/quality gates often run before compile and
        # would mask compile errors - they run in the strict gate afterwards (run_strict_gate).
        cmd = [self.exe, "-B", "-ntp", "clean", "verify"] + QUALITY_SKIP if self.tool == "maven" else [self.exe, "clean", "build"]
        return run(cmd + self.extra, self.root, log, self.env, label=f"build + tests ({stage})")


# --------------------------------------------------------------------------- #
# migrate
# --------------------------------------------------------------------------- #
@dataclass
class Stage:
    key: str
    title: str
    recipes: list
    artifacts: list
    java_fix: bool = False
    boot_line: str | None = None      # Boot line this stage ends on (drives post-fixers / cloud train)
    legacy: bool = False              # run the legacy-library codemods before the recipes
    bump_to: str | None = None        # set the Boot version directly (no OpenRewrite upgrade recipe exists)


RECIPE_PROPS_4_1 = "org.openrewrite.java.spring.boot4.SpringBootProperties_4_1"


def plan_stages(target: str, java: int, junit4: bool, spring_v: str, extra_recipes: list[str], openjpa: bool = False) -> list[Stage]:
    sp, mj, tf = f"{R_SPRING}:{spring_v}", f"{R_MIGRATE}:RELEASE", f"{R_TESTING}:RELEASE"
    arts = [sp] + ([tf] if junit4 else [])
    stages = [Stage("1-boot-2.7-latest", "Spring Boot 2.7 -> latest 2.7.x (safe checkpoint)", [RECIPE_2_7], [sp])]
    if openjpa:
        stages.append(Stage(OPENJPA_STAGE, "OpenJPA -> Hibernate (on Boot 2.7 / Hibernate 5.6, before the Spring 6 jump)", [], []))
    r3 = [RECIPE_3_5, RECIPE_JAVA[java]] + ([RECIPE_JUNIT5] if junit4 else [])
    stages.append(Stage("2-boot-3.5", f"Spring Boot 3.5 / Spring 6 / Jakarta EE 10 / Java {java}", r3, arts + [mj],
                        java_fix=True, boot_line="3.5", legacy=True))
    if target in ("4.0", "4.1"):
        stages.append(Stage("3-boot-4.0", "Spring Boot 4.0 / Spring Framework 7", [RECIPE_4_0], arts, java_fix=True, boot_line="4.0"))
    if target == "4.1":
        stages.append(Stage("4-boot-4.1", "Spring Boot 4.1 (longest-supported line)", [RECIPE_PROPS_4_1], [sp], java_fix=True,
                            boot_line="4.1", bump_to="4.1"))
    if extra_recipes:
        stages[-1].recipes += extra_recipes
    return stages


def cmd_migrate(a) -> int:
    root = Path(a.path).resolve()
    if not root.is_dir():
        raise MigrationError(f"Not a directory: {root}")
    env = build_env(a.java_home)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report_dir = Path(a.report_dir).resolve() if a.report_dir else root.parent / f"{root.name}-migration-report-{stamp}"
    log_dir = report_dir / "logs"
    report_dir.mkdir(parents=True, exist_ok=True)
    start_stall_diagnostics(log_dir)

    # ---- pre-flight ------------------------------------------------------
    say(f"[preflight] project: {root}\n[preflight] report dir: {report_dir}")
    jm = java_major(env)
    if jm is None:
        raise MigrationError("`java` not found. Install JDK 17+ (or pass --java-home).")
    if jm < 17:
        raise MigrationError(f"Running on JDK {jm}. Spring Boot 3+ needs JDK 17+; install it or pass --java-home.")
    say(f"[preflight] JDK {jm}")
    if not a.no_git:
        if git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
            raise MigrationError("Not a git repository. Run `git init && git add -A && git commit` first, or pass --no-git (not recommended).")
        if git(root, "status", "--porcelain").strip() and not a.allow_dirty:
            raise MigrationError("Working tree has uncommitted changes. Commit/stash them or pass --allow-dirty.")
    pre = scan(root)
    info = pre["info"]
    if not info["tool"]:
        raise MigrationError("No pom.xml / build.gradle found in the project root.")
    if not info["boot_version"] and info["tool"] == "maven":
        exe = str(root / "mvnw") if (root / "mvnw").exists() else "mvn"
        info["boot_version"] = effective_boot_version(root, exe, shlex.split(a.build_args or ""), env)
        if info["boot_version"]:
            say(f"[preflight] Spring Boot {info['boot_version']} comes through a company parent/BOM")
    say(f"[preflight] {info['tool']} project, Spring Boot {info['boot_version'] or 'not detected'}, Java {info['java_version'] or 'from parent'}")
    bv = info["boot_version"] or "2.7"
    try:
        major, minor = int(bv.split(".")[0]), int(bv.split(".")[1])
    except (ValueError, IndexError):
        major, minor = 2, 7
    target_t = tuple(int(x) for x in a.target.split("."))
    if a.openjpa_only:
        if a.no_openjpa:
            raise MigrationError("--openjpa-only and --no-openjpa contradict each other")
        if a.dry_run:
            raise MigrationError("--openjpa-only has no dry run; use `spring_migrate.py openjpa <copy of the project>` to preview the edits")
        if major >= 3:
            raise MigrationError(f"--openjpa-only converts on Spring Boot 2.x (Hibernate 5.6, javax); this project is on Boot {bv}")
        say("[preflight] --openjpa-only: OpenJPA -> Hibernate on the current Spring Boot "
            f"{bv} (Hibernate 5.6, javax) - no Spring Boot upgrade")
    elif (major, minor) >= target_t and not getattr(a, "only_stages", None):
        say(f"[preflight] project is already on Spring Boot {bv}; target {a.target} reached.")
        return 0
    resuming = major >= 3
    (report_dir / "scan-before.md").write_text(render_scan(pre, "Pre-migration scan"), encoding="utf-8")
    blockers = [f for f in pre["findings"].values() if f.hits and f.rule.severity == "blocker" and f.rule.kind == "manual"]
    if blockers and not a.force:
        say("\n[preflight] BLOCKERS that automation cannot fix:")
        for f in blockers:
            say(f"  - {f.rule.title} ({len(f.hits)} hit(s))")
        say(f"See {report_dir/'scan-before.md'}. Fix them first (they will not compile/start on Boot 3) or re-run with --force.")
        return 2

    junit4 = bool(pre["findings"]["junit4"].hits)
    use_openjpa = (openjpa_present(pre) or a.openjpa) and not a.no_openjpa
    if use_openjpa:
        say("[preflight] OpenJPA detected -> adding an OpenJPA -> Hibernate stage")
    stages = plan_stages(a.target, a.java, junit4, a.rewrite_spring_version, a.extra_recipe or [], use_openjpa)
    if a.openjpa_only:
        # only the OpenJPA stage; whether OpenJPA also comes in through a company dependency is known after detection
        stages = [Stage(OPENJPA_STAGE, "OpenJPA -> Hibernate (on the current Boot 2.x / Hibernate 5.6, javax)", [], [])]
    builder = Builder(root, info["tool"], env, log_dir, shlex.split(a.build_args or ""), a.rewrite_plugin_version,
                      rewrite_extra=shlex.split(a.rewrite_args or ""), skip_frontend=a.skip_frontend,
                      rewrite_frontend=a.rewrite_frontend, no_fork=a.rewrite_no_fork,
                      format_goal=a.format_goal)
    if a.no_format:
        builder.format_goal = None

    only = getattr(a, "only_stages", None)
    if only:
        # catchup: exactly the stages the user chose, whatever the version says (a partly done stage runs again;
        # recipes and fixers are idempotent)
        if OPENJPA_STAGE in only and not any(st.key == OPENJPA_STAGE for st in stages):
            at = next((i for i, st in enumerate(stages) if st.key.startswith("2-")), len(stages))
            stages.insert(at, Stage(OPENJPA_STAGE, "OpenJPA -> Hibernate (on Boot 2.7 / Hibernate 5.6, before the Spring 6 jump)", [], []))
        stages = [st for st in stages if st.key in only]
        say(f"[preflight] catch-up stage(s): {', '.join(st.key for st in stages)}")
    elif resuming:
        done = lambda st: st.key[0] == "1" or (st.key.startswith("2-") and (major, minor) >= (3, 5)) or \
            (st.key.startswith("3-") and major >= 4)
        stages = [st for st in stages if not done(st)]
        if not stages:
            say(f"[preflight] already on Spring Boot {bv}; target {a.target} reached.")
            return 0
        say(f"[preflight] Boot {bv} detected -> resuming with stage(s): {', '.join(st.key for st in stages)}")

    # ---- dry run ---------------------------------------------------------
    if a.dry_run:
        say("[dry-run] running the final-stage recipes against current code; nothing is modified.")
        recipes = [r for s in stages[1:] for r in s.recipes]
        arts = sorted({x for s in stages for x in s.artifacts})
        code = builder.rewrite("dry-run", recipes, arts, dry=True)
        more = raise_maven_heap(root, builder.env) if code and builder.tool == "maven" and \
            ran_out_of_memory(log_dir / "dry-run-rewrite.log") else None
        if more:
            say(f"[dry-run] OpenRewrite ran out of memory; running it again with more heap for Maven ({more})")
            code = builder.rewrite("dry-run", recipes, arts, dry=True)
        patches = module_outputs(root, "target/rewrite/rewrite.patch", "build/reports/rewrite/rewrite.patch")
        for p in patches:
            shutil.copy(p, report_dir / "rewrite.patch")
        say(f"[dry-run] rewrite exit code {code}. Patch copied to {report_dir/'rewrite.patch'}" if patches
            else f"[dry-run] exit code {code}; no patch produced (see logs in {log_dir}).")
        return code

    # ---- branch ----------------------------------------------------------
    branch = "migrate/openjpa-to-hibernate" if a.openjpa_only else f"migrate/spring-boot-{a.target}"
    created_branch = False
    if not a.no_git:
        current = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if getattr(a, "in_place", False):
            branch = current
            say(f"[git] working on your branch {branch} (no new branch)")
        elif current.startswith("migrate/"):
            branch = current
            say(f"[git] continuing on branch {branch}")
        else:
            git(root, "checkout", "-b", branch)
            created_branch = True
            say(f"[git] created branch {branch}")

    # ---- baseline --------------------------------------------------------
    results = []
    todo_pre: list[str] = []
    if not a.skip_tests and not a.skip_baseline and not resuming and (a.no_git or created_branch):
        say("[baseline] build + tests on the ORIGINAL code (so you can tell old failures from new ones)")
        t0 = time.time()
        code = builder.verify("0-baseline")
        results.append(("0-baseline", "Baseline build+tests on 2.7", code == 0, time.time() - t0, ""))
        if code != 0:
            say("[baseline] FAILED on the ORIGINAL code:")
            show_errors(log_dir / "0-baseline-build.log")
            if not a.force:
                say("[baseline] OpenRewrite needs a compilable project, so stopping. Fix the build first (JDK mismatch? missing "
                    "settings.xml -> use --build-args?), or re-run with --skip-baseline / --force.")
                if created_branch:
                    git(root, "checkout", "-q", "-")
                    git(root, "branch", "-q", "-D", branch)
                return 2
        else:
            say("[baseline] OK")

    # ---- company / internal dependencies --------------------------------
    dep_plan = None
    if a.dependency_plan:
        dep_plan = json.loads(Path(a.dependency_plan).read_text(encoding="utf-8"))
        say(f"[deps] using {a.dependency_plan}")
    elif info["tool"] == "maven" and not a.no_dependency_detection:
        dep_repo = MavenRepo(root, builder.exe, builder.extra, env, log_dir)
        dep_repo.refresh = a.refresh_dependency_versions
        dep_plan = detect_dependency_plan(root, dep_repo, a.target, a.internal_group or [], openjpa_stage=use_openjpa or a.openjpa_only)
        if a.interactive:
            dep_plan = interactive_plan(dep_plan)
    if dep_plan:
        (report_dir / DEP_PLAN_FILE).write_text(json.dumps(dep_plan, indent=2) + "\n", encoding="utf-8")
        for d in dep_plan["dependencies"]:
            if d.get("upgrades") or not d.get("status", "").startswith(("no Spring", "current")):
                say(f"[deps] {d['coordinate']} {d['current']}: {d.get('status', '')} "
                    + " ".join(f"{l}->{v}" for l, v in d.get("upgrades", {}).items()))
                if d.get("status", "").startswith("NO compatible"):
                    todo_pre.append(f"`{d['coordinate']}` {d['current']}: {d['status']}")
        say(f"[deps] plan: {report_dir / DEP_PLAN_FILE} (edit and pass with --dependency-plan to change choices)")
        if dep_plan.get("openjpaViaDependencies") and not a.no_openjpa and not any(st.key == OPENJPA_STAGE for st in stages) \
                and any(st.key.startswith("2-") for st in stages):
            say("[deps] OpenJPA comes in through a dependency -> adding the OpenJPA -> Hibernate stage")
            at = next(i for i, st in enumerate(stages) if st.key.startswith("2-"))
            stages.insert(at, Stage(OPENJPA_STAGE, "OpenJPA -> Hibernate (on Boot 2.7 / Hibernate 5.6, before the Spring 6 jump)", [], []))

    if a.openjpa_only and not (use_openjpa or (dep_plan or {}).get("openjpaViaDependencies")):
        say("[preflight] --openjpa-only: no OpenJPA found in the code, build files or company dependencies - nothing to do "
            "(add --openjpa to convert anyway)")
        if created_branch:
            git(root, "checkout", "-q", "-")
            git(root, "branch", "-q", "-D", branch)
        return 0
    # ---- stages ----------------------------------------------------------
    todo_all: list[str] = list(todo_pre)
    failed_stage = None
    rewrite_failed = False
    say("[plan] " + " | ".join(f"{st.key}: {st.title}" for st in stages))
    for st_i, st in enumerate(stages):
        say(f"\n[stage {st.key}] {st.title}")
        say(f"  {progress_bar(st_i, len(stages))} stage {st_i + 1} of {len(stages)}, {_minutes(time.time() - _RUN_T0)} since the start")
        t0 = time.time()
        changes = []
        wiring_before = wiring_snapshot(root)
        # Boot 4 stopped managing some versions (spring-retry, ...): remember what the build resolves before the upgrade
        boot_before = managed_versions(root, builder.exe, builder.extra, env) \
            if (st.boot_line or "").startswith("4") and builder.tool == "maven" and (root / "pom.xml").exists() else None
        if st.key == OPENJPA_STAGE:
            stage_rev = git(root, "rev-parse", "HEAD").strip() if not a.no_git else None
            providers_before = jpa_provider_profiles(root)
            step("OpenJPA -> Hibernate: code, mappings and configuration")
            changes, todo = migrate_openjpa(root, semantics=not a.no_openjpa_semantics,
                                            missing_refs=a.openjpa_missing_references, compat=a.openjpa_compat)
            todo += check_provider_profiles(root, providers_before)
            if dep_plan:
                c_, t_ = apply_plan_safely(root, dep_plan, HIBERNATE_LINE, builder.exe, builder.extra, env)
                changes += c_
                todo_all += t_
            todo_all += todo
            for c in changes:
                say(f"  openjpa: {c}")
            for t in todo:
                say(f"  TODO {t}")
            code, dl = 0, []
        else:
            base_rev = migration_base(root) if not a.no_git else None
            stage_rev = git(root, "rev-parse", "HEAD").strip() if not a.no_git else None
            pre_changes = []
            if st.legacy and not a.no_legacy:
                pre_changes, todo = run_legacy_codemods(root)
                todo_all += todo
                for c in pre_changes:
                    say(f"  legacy: {c}")
            if st.bump_to:
                bv_new = boot_version_for(st.bump_to)
                for c in bump_boot(root, bv_new):
                    pre_changes.append(c)
                    say(f"  bump: {c}")
            code, dl, heap_tried, more_heap = 1, [], False, None
            for attempt in range(1, a.retries + 3):
                code = builder.rewrite(st.key, st.recipes, st.artifacts, dry=False) if st.recipes else 0
                dl = rewrite_had_download_failures(log_dir / f"{st.key}-rewrite.log") if st.recipes else []
                if code == 0 and not dl:
                    break
                more_heap = None
                if code != 0 and not dl and not heap_tried and builder.tool == "maven" and \
                        ran_out_of_memory(log_dir / f"{st.key}-rewrite.log"):
                    heap_tried = True
                    more_heap = raise_maven_heap(root, builder.env)
                # only repository/download problems are worth retrying, and a JVM out of memory once with more heap;
                # a build or recipe failure would fail again
                last = not more_heap and (attempt > a.retries or not dl)
                if not a.no_git and not a.allow_dirty:
                    # the tree was clean when we started -> discard the partial edits; redo our pre-steps only for a retry,
                    # so a final failure leaves a clean tree that a re-run can start from
                    git(root, "reset", "-q", "--hard", "HEAD")
                    git(root, "clean", "-fdq")
                    if not last:
                        if st.legacy and not a.no_legacy:
                            run_legacy_codemods(root)
                        if st.bump_to:
                            bump_boot(root, boot_version_for(st.bump_to))
                if last:
                    break
                if more_heap:
                    say(f"[stage {st.key}] OpenRewrite ran out of memory; running it again with more heap for Maven "
                        f"({more_heap} for the rest of this run; to choose it yourself, set MAVEN_OPTS=-Xmx<size>)")
                    continue
                say(f"[stage {st.key}] attempt {attempt} failed (repository/download problem); retrying in 30s")
                time.sleep(30)
            if code != 0 or dl:
                results.append((st.key, st.title, False, time.time() - t0, "OpenRewrite failed - see rewrite log"))
                failed_stage = st.key
                rewrite_failed = True
                if dl:
                    say(f"[stage {st.key}] OpenRewrite could not download artifacts, so it would have skipped edits silently. "
                        f"Nothing was committed for this stage. Check network/proxy, rate limits, or pass your mirror via "
                        f"--build-args \"-s settings.xml\":")
                    for l in dl:
                        say(f"    {l}")
                    say(f"    (full log: {log_dir / (st.key + '-rewrite.log')})")
                else:
                    say(f"[stage {st.key}] OpenRewrite failed (exit {code}):")
                    show_errors(log_dir / f"{st.key}-rewrite.log")
                break
        if st.boot_line and dep_plan and not (code != 0 or dl) and not (st.legacy and not a.no_legacy):
            c_, t_ = apply_plan_safely(root, dep_plan, st.boot_line, builder.exe, builder.extra, env)
            todo_all += t_
            for c in c_:
                pre_changes.append(c)
                say(f"  deps: {c}")
        if st.legacy and not a.no_legacy and not (code != 0 or dl):
            post_c, post_t = run_legacy_codemods(root, "post")
            if dep_plan and st.boot_line:
                c_, t_ = apply_plan_safely(root, dep_plan, st.boot_line, builder.exe, builder.extra, env)
                post_c += c_
                post_t += t_
            todo_all += post_t
            pre_changes += post_c
            for c in post_c:
                say(f"  legacy: {c}")
        if not st.java_fix and st.key != OPENJPA_STAGE and not (code != 0 or dl):
            for c in fix_springdoc(root, st.boot_line or "2.7"):
                pre_changes.append(c)
                say(f"  fixer: {c}")
        if st.java_fix:
            step(f"code fixes for Boot {st.boot_line or '3.5'}")
            changes, todo = run_fixers(root, a.java, st.boot_line or "3.5", base_rev,
                                       trailing_slash=st.key.startswith("2-") and not a.no_trailing_slash_compat,
                                       stage_rev=stage_rev, boot_version=stage_boot_version(root, builder, env),
                                       extra=builder.extra, db2_platform=a.db2_platform,
                                       openjpa_semantics=not a.no_openjpa_semantics,
                                       missing_refs=a.openjpa_missing_references, compat=a.openjpa_compat)
            todo_all += todo
            if builder.tool == "maven":
                changes += fix_java_level(root, a.java, builder.exe, builder.extra, env)
                if not (st.boot_line or "3.5").startswith("2"):
                    pc_, pt_ = fix_parameter_names(root, builder.exe, builder.extra, env)
                    changes += pc_
                    todo_all += pt_
            for c in changes:
                say(f"  fixer: {c}")
            changes = pre_changes + changes
        if not st.java_fix:
            changes = changes + pre_changes if st.key != OPENJPA_STAGE else changes
        if boot_before is not None and not (code != 0 or dl):
            gc_, gt_ = fill_management_gaps(root, boot_before, builder.exe, builder.extra, env, new_bom=f"Spring Boot {st.boot_line}",
                                            old_bom="Spring Boot 3.5" if st.boot_line == "4.0" else "the previous Boot line",
                                            target=f"Boot {st.boot_line} / Spring Framework 7")
            changes += gc_
            todo_all += gt_
            for c in gc_:
                say(f"  deps: {c}")
        if not (code != 0 or dl):
            wc, wt = guard_wiring(root, wiring_before)
            for c in wc:
                say(f"  wiring: {c}")
            for t in wt:
                say(f"  TODO {t}")
            changes += wc
            todo_all += wt
        note = f"{len(changes)} tool change(s)"
        if not a.no_git and builder.format_goal and not (code != 0 or dl):
            base = stage_rev if st.key != OPENJPA_STAGE else git(root, "rev-parse", "HEAD").strip()
            changed = [f for f in git(root, "diff", "--name-only", base).split() + git(root, "ls-files", "--others", "--exclude-standard").split()
                       if f.endswith((".java", ".kt", ".groovy")) and (root / f).exists()]
            notes = builder.format(st.key, changed)
            if notes is None:
                say(f"[stage {st.key}] no Spotless configured in this build - formatting skipped (use --format-goal for another formatter)")
            for n_ in notes or []:
                say(f"  format: {n_}")
        if not a.no_git and not (code != 0 or dl):
            write_state(root, target=None if a.openjpa_only else a.target, java=None if a.openjpa_only else a.java, boot_line=st.boot_line or "2.7", stage=st.key,
                        no_trailing_slash_compat=a.no_trailing_slash_compat or None, skip_frontend=a.skip_frontend or None,
                        format_goal=a.format_goal, no_legacy=a.no_legacy or None, db2_platform=a.db2_platform,
                        openjpa_only=a.openjpa_only or None, openjpa_compat=a.openjpa_compat or None)
        if not a.no_git and git(root, "status", "--porcelain").strip():
            git(root, "add", "-A")
            msg = f"chore(migration): {st.title}\n\nAutomated by spring-migrate {__version__} (OpenRewrite: {', '.join(st.recipes)})"
            r = git_run(root, "commit", "-q", "-m", msg)
            if r.returncode != 0:
                raise MigrationError(f"git commit failed (is user.name/user.email set?): {r.stderr.strip()}")
            say(f"[git] committed stage {st.key}")
        ok = True
        if not a.skip_tests:
            say(f"[stage {st.key}] build + tests" + (" (with spring-boot-properties-migrator)" if st.boot_line and not a.no_properties_migrator else ""))
            saved = add_properties_migrator(root) if st.boot_line and not a.no_properties_migrator else {}
            try:
                ok = builder.verify(st.key) == 0
                for rnd in range(1, AUTOFIX_ROUNDS + 1):      # javac reports the next errors once these are gone
                    if ok:
                        break
                    builder._test_cp = None
                    fixed = autofix_compile_errors(root, log_dir / f"{st.key}-build.log", builder.test_classpath)
                    if not fixed:
                        break
                    for c in fixed:
                        say(f"  autofix: {c}")
                    if not a.no_git:
                        restore_files(saved)
                        git(root, "add", "-A")
                        git(root, "commit", "-q", "-m", f"chore(migration): fix compile errors with one safe fix ({st.key}, round {rnd})")
                        saved = add_properties_migrator(root) if saved else {}
                    say(f"[stage {st.key}] build + tests again after the compile fixes (round {rnd})")
                    ok = builder.verify(f"{st.key}-autofix{rnd}") == 0
                    if not ok:
                        (log_dir / f"{st.key}-build.log").write_bytes((log_dir / f"{st.key}-autofix{rnd}-build.log").read_bytes())
            finally:
                restore_files(saved)
            if saved:
                renames, gone = parse_properties_migrator(collect_test_output(root, log_dir / f"{st.key}-build.log"))
                fixed = apply_property_renames(root, renames)
                for k, why in gone.items():
                    todo_all.append(f"property `{k}` is no longer supported: {why}")
                if fixed:
                    for c in fixed:
                        say(f"  props-migrator: {c}")
                    if not a.no_git:
                        git(root, "add", "-A")
                        git(root, "commit", "-q", "-m", f"chore(migration): property renames reported by spring-boot-properties-migrator ({st.key})")
                    say(f"[stage {st.key}] re-running build + tests without the migrator")
                    ok = builder.verify(st.key + "-props") == 0
                elif renames == {} and not ok:
                    pass
            strict_log = None
            if ok and not a.no_strict_gate and builder.tool == "maven":
                profiles = a.ci_profile or ci_profiles(root)
                say(f"[stage {st.key}] strict gate: the project's own verification"
                    + (f" (profile(s) {', '.join(profiles)})" if profiles else " (enforcer and quality plugins, nothing skipped)"))
                sok, strict_log, sc, stodo = run_strict_gate(root, builder, st.key, profiles, a.no_git,
                                                             local_repository(builder.extra, env))
                todo_all += stodo
                if sc:
                    say(f"[stage {st.key}] build + tests again with the aligned versions")
                    ok = builder.verify(st.key + "-aligned") == 0
                    if not ok:
                        (log_dir / f"{st.key}-build.log").write_bytes((log_dir / f"{st.key}-aligned-build.log").read_bytes())
                if ok and not sok:
                    ok = False
                    say(f"[stage {st.key}] the code builds and the tests pass, but the project's strict verification fails")
            say(f"[stage {st.key}] {'build OK' if ok else 'BUILD/TESTS FAILED'} ({_minutes(time.time() - t0)} for the stage)")
            if not ok:
                show_errors(strict_log if strict_log and strict_log.exists() and (log_dir / f"{st.key}-build.log").exists()
                            and "BUILD SUCCESS" in (read(log_dir / f"{st.key}-build.log") or "") else log_dir / f"{st.key}-build.log")
        results.append((st.key, st.title, ok, time.time() - t0, note))
        if not ok:
            failed_stage = st.key
            break

    # ---- runtime checks: context refresh (placeholders, beans, profiles) ---
    smoke_ok = None
    if not failed_stage and not a.skip_tests and a.smoke_test != "off" and builder.tool == "maven":
        final_line = HIBERNATE_LINE if a.openjpa_only else next((st.boot_line for st in reversed(stages) if st.boot_line), None)
        if dep_plan and final_line:
            pc, pt = new_required_placeholders(root, dep_plan, final_line, local_repository(builder.extra, env), builder.test_classpath())
            for c in pc:
                say(f"  placeholders: {c}")
            todo_all += pt
            if pc and not a.no_git:
                git(root, "add", "-A")
                git(root, "commit", "-q", "-m", "chore(migration): properties newly required by upgraded company libraries")
        say("\n[check] context smoke test: does every application context start?")
        profiles = [x for x in re.split(r"[,\s]+", a.smoke_profiles or "") if x]
        smoke_ok, sc, st_ = run_context_smoke(root, builder, "final", profiles, a.no_git)
        todo_all += st_
        if smoke_ok is False:
            say("[check] the application context does not start - see the BLOCKING items in the report")
    # ---- jars still compiled against javax.* (only wrong from Boot 3 on) ---
    if not failed_stage and not a.skip_tests and not a.openjpa_only:
        direct = {a for bf in build_files(root) for _, _, _, a in pom_dependency_blocks(read(bf) or "") if a}
        bad = javax_jars(builder.classpath(), direct)
        for j in bad:
            todo_all.append(f"dependency `{Path(j).name}` still references javax.* EE types and will fail at runtime - "
                            f"upgrade it to a Jakarta version (or run it through the Eclipse Transformer)")
        if bad:
            say(f"[check] {len(bad)} dependency jar(s) still reference javax.* - see the report")
    # ---- report ----------------------------------------------------------
    post = scan(root)
    (report_dir / "scan-after.md").write_text(render_scan(post, "Post-migration scan"), encoding="utf-8")
    todo_all += [m for m in FIXER_ERRORS if m not in todo_all]
    write_report(report_dir, root, a, pre, post, results, todo_all, failed_stage, branch if not a.no_git else None, dep_plan)
    say(f"\n[done] report: {report_dir/'MIGRATION_REPORT.md'}")
    if failed_stage and rewrite_failed:
        say(f"[done] stopped at stage {failed_stage}: OpenRewrite failed, nothing of this stage was committed and the working tree "
            f"is clean. Fix the cause (see above), then re-run `spring-migrate migrate` - it continues with this stage.")
    elif failed_stage:
        say(f"[done] stopped at stage {failed_stage}. Automated changes are committed; fix the build on top of them, "
            f"then re-run `spring-migrate migrate` for the remaining stages (it detects the current version).")
        return 1
    if smoke_ok is False:
        say("[done] all stages build and test green, but the application context does not start (see BLOCKING in the report)")
        return 1
    return 0


def write_report(report_dir, root, a, pre, post, results, todo, failed_stage, branch, dep_plan=None):
    before, after = scan_counts(pre), scan_counts(post)
    rules = {r.id: r for r in RULES}
    L = ["# Migration report", "",
         f"- Project: `{root}`", f"- Target: Spring Boot {a.target}, Java {a.java}",
         f"- Branch: `{branch}`" if branch else "- Branch: (git disabled)",
         f"- Result: **{'STOPPED at ' + failed_stage if failed_stage else 'all stages completed'}**", "",
         "## Stages", "", "| Stage | Status | Time | Notes |", "|---|---|---|---|"]
    for key, title, ok, secs, note in results:
        L.append(f"| {title} | {'OK' if ok else 'FAILED'} | {secs:0.0f}s | {note} |")
    L += ["", "## Findings before -> after", "", "| Finding | Kind | Before | After |", "|---|---|---|---|"]
    for k in sorted(set(before) | set(after), key=lambda k: (SEV_ORDER[rules[k].severity], k)):
        L.append(f"| {rules[k].title} | {KIND_LABEL[rules[k].kind]} | {before.get(k, 0)} | {after.get(k, 0)} |")
    left = [k for k in after if rules[k].kind != "auto"]
    L += ["", "## Manual follow-ups", ""]
    L += [f"- **{rules[k].title}** ({after[k]} hit(s)): {rules[k].advice}" for k in left] or ["- none detected by the scanner"]
    L += [f"- {t}" for t in dict.fromkeys(todo)]  # the post-fixers run on every stage: each finding once
    if openjpa_present(pre):
        L += [""] + openjpa_section(root)
    if dep_plan:
        L += [""] + render_dependency_plan(dep_plan).splitlines()
    L += ["", "## Always review", ""] + [f"- {c}" for c in CHECKLIST]
    L += ["", "See `scan-after.md` for file/line locations and `logs/` for full build output.", ""]
    (report_dir / "MIGRATION_REPORT.md").write_text("\n".join(L), encoding="utf-8")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def cmd_scan(a) -> int:
    root = Path(a.path).resolve()
    res = scan(root)
    if a.json:
        payload = {"info": res["info"], "findings": {k: {"severity": v.rule.severity, "kind": v.rule.kind, "title": v.rule.title,
                   "count": len(v.hits), "hits": v.hits[:50]} for k, v in res["findings"].items() if v.hits}}
        text = json.dumps(payload, indent=2)
    else:
        text = render_scan(res)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        say(f"written {a.out}")
    else:
        print(text)
    return 0


def cmd_fix(a) -> int:
    root = Path(a.path).resolve()
    changes, todo = run_fixers(root, a.java, db2_platform=a.db2_platform)
    for c in changes:
        say(c)
    for t in todo:
        say(f"TODO {t}")
    say(f"{len(changes)} change(s)")
    return 0


def cmd_openjpa(a) -> int:
    root = Path(a.path).resolve()
    changes, todo = migrate_openjpa(root, missing_refs=a.openjpa_missing_references, compat=a.openjpa_compat)
    for c in changes:
        say(c)
    for t in todo:
        say(f"TODO {t}")
    say(f"{len(changes)} change(s). Review with `git diff`, then build.")
    return 0


def cmd_deps(a) -> int:
    root = Path(a.path).resolve()
    if not (root / "pom.xml").exists():
        raise MigrationError("dependency detection resolves through Maven: no pom.xml found "
                             "(for Gradle, write the plan by hand - see README - and pass it with --dependency-plan)")
    env = build_env(getattr(a, "java_home", None))
    exe = str(root / "mvnw") if (root / "mvnw").exists() else "mvn"
    log_dir = Path(tempfile.mkdtemp(prefix="spring-migrate-deps-"))
    repo = MavenRepo(root, exe, shlex.split(a.build_args or ""), env, log_dir)
    repo.refresh = a.refresh_dependency_versions
    plan = detect_dependency_plan(root, repo, a.target, a.internal_group or [])
    if a.interactive:
        plan = interactive_plan(plan)
    out = Path(a.out or root.parent / f"{root.name}-{DEP_PLAN_FILE}")
    write_file(out, json.dumps(plan, indent=2) + "\n")
    print(render_dependency_plan(plan))
    say(f"written {out} (logs: {log_dir}). Use it with: migrate {a.path} --dependency-plan {out}")
    return 0


def read_state(root: Path) -> dict:
    f = root / STATE_FILE
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except (ValueError, OSError):
        return {}


def write_state(root: Path, **fields):
    """Committed with every stage: what the branch was migrated with (no paths or credentials)."""
    st = read_state(root)
    st.update({k: v for k, v in fields.items() if v is not None})
    st["tool_version"] = __version__
    st["updated"] = dt.datetime.now().isoformat(timespec="seconds")
    f = root / STATE_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def cmd_update(a) -> int:
    """Apply the fixes of this tool version to a branch an earlier version already migrated."""
    root = Path(a.path).resolve()
    env = build_env(a.java_home)
    if git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        raise MigrationError("update works on the migration branch (a git repository)")
    if git(root, "status", "--porcelain").strip() and not a.allow_dirty:
        raise MigrationError("Working tree has uncommitted changes. Commit/stash them or pass --allow-dirty.")
    state = read_state(root)
    info = detect_build(root)
    if not info["tool"]:
        raise MigrationError("No pom.xml / build.gradle found.")
    exe = (str(root / "mvnw") if (root / "mvnw").exists() else "mvn") if info["tool"] == "maven" else \
        (str(root / "gradlew") if (root / "gradlew").exists() else "gradle")
    extra = shlex.split(a.build_args or "")
    bv = info["boot_version"]
    if (not bv or bv.startswith("${")) and info["tool"] == "maven":
        bv = effective_boot_version(root, exe, extra, env)
    openjpa_branch = bool(bv) and not bv.startswith("${") and int(bv.split(".")[0]) < 3 and \
        (state.get("openjpa_only") or state.get("stage") == OPENJPA_STAGE or migrated_from_openjpa(root)
         or (not openjpa_present(scan(root)) and bool(original_openjpa_settings(root))))
    if not openjpa_branch and (not bv or int(bv.split(".")[0]) < 3):
        raise MigrationError(f"this branch is on Spring Boot {bv or '?'} - run `migrate` first; `update` refreshes migrated branches")
    line = ".".join(bv.split(".")[:2])
    line = line if line in ("3.5", "4.0", "4.1") else ("3.5" if bv.startswith("3") else "4.1")
    java = a.java or state.get("java") or int(re.sub(r"^1\.", "", info["java_version"] or "17").split(".")[0])
    old = state.get("tool_version", "before 2.1.0 (no state file)")
    say(f"[update] {root} - Spring Boot {bv}, Java {java}, migrated with spring-migrate {old}, now {__version__}")
    news = [t for v, t in CHANGELOG if not state.get("tool_version") or vtuple(v) > vtuple(state["tool_version"])]
    for t in news:
        say(f"[update]   new: {t}")
    report_dir = Path(a.report_dir).resolve() if a.report_dir else root.parent / f"{root.name}-update-{dt.datetime.now():%Y%m%d-%H%M%S}"
    log_dir = report_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    start_stall_diagnostics(log_dir)
    builder = Builder(root, info["tool"], env, log_dir, extra, None, skip_frontend=a.skip_frontend or state.get("skip_frontend", False),
                      format_goal=a.format_goal or state.get("format_goal"))
    if a.no_format:
        builder.format_goal = None
    stage_rev = git(root, "rev-parse", "HEAD").strip()
    db2 = a.db2_platform or state.get("db2_platform")
    compat = a.openjpa_compat or state.get("openjpa_compat") or "code"
    if openjpa_branch:
        # an OpenJPA-only branch (still Boot 2.x): re-run the idempotent OpenJPA -> Hibernate conversion of this version
        say("[update] OpenJPA -> Hibernate branch on Spring Boot 2.x: applying this version's OpenJPA conversion")
        changes, todo = migrate_openjpa(root, semantics=not a.no_openjpa_semantics,
                                        missing_refs=a.openjpa_missing_references, compat=compat)
        todo += [t for t in check_provider_profiles(root, jpa_provider_profiles(root)) if t.startswith("BLOCKING")]
    else:
        changes, todo = run_fixers(root, java, line, migration_base(root), trailing_slash=not state.get("no_trailing_slash_compat", False),
                                   stage_rev=stage_rev, boot_version=bv, extra=extra, db2_platform=db2,
                                   openjpa_semantics=not a.no_openjpa_semantics,
                                   missing_refs=a.openjpa_missing_references, compat=compat)
        if info["tool"] == "maven":
            changes += fix_java_level(root, java, exe, extra, env)
            if not line.startswith("2"):
                pc_, pt_ = fix_parameter_names(root, exe, extra, env)
                changes += pc_
                todo += pt_
    for c in changes:
        say(f"  fixer: {c}")
    for t in todo:
        say(f"  TODO {t}")
    changed = [f for f in git(root, "diff", "--name-only", stage_rev).split() + git(root, "ls-files", "--others", "--exclude-standard").split()
               if f.endswith((".java", ".kt", ".groovy")) and (root / f).exists()]
    for n_ in builder.format("update", changed) or []:
        say(f"  format: {n_}")
    write_state(root, java=java, boot_line=line, target=state.get("target"), db2_platform=db2, openjpa_compat=compat)
    git(root, "add", "-A")
    if git(root, "status", "--porcelain").strip():
        msg = (f"chore(migration): spring-migrate update {state.get('tool_version', 'pre-2.1.0')} -> {__version__}\n\n"
               + "\n".join(f"- {c}" for c in changes[:40]))
        r = git_run(root, "commit", "-q", "-m", msg)
        if r.returncode != 0:
            raise MigrationError(f"git commit failed: {r.stderr.strip()}")
        say(f"[git] committed {len(changes)} update change(s)" if changes else "[git] no code changes; recorded the tool version in .spring-migrate/state.json")
    else:
        say("[update] nothing to change - the branch already has every fix of this version")
    if a.skip_tests:
        return 0
    say("[update] build + tests")
    ok = builder.verify("update") == 0
    for rnd in range(1, AUTOFIX_ROUNDS + 1):
        if ok:
            break
        builder._test_cp = None
        fixed = autofix_compile_errors(root, log_dir / "update-build.log", builder.test_classpath)
        if not fixed:
            break
        for c in fixed:
            say(f"  autofix: {c}")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", f"chore(migration): fix compile errors with one safe fix (update, round {rnd})")
        say(f"[update] build + tests again after the compile fixes (round {rnd})")
        ok = builder.verify(f"update-autofix{rnd}") == 0
        if not ok:
            (log_dir / "update-build.log").write_bytes((log_dir / f"update-autofix{rnd}-build.log").read_bytes())
    strict_log = None
    if ok and not a.no_strict_gate and info["tool"] == "maven":
        profiles = a.ci_profile or ci_profiles(root)
        say("[update] strict gate" + (f" (profile(s) {', '.join(profiles)})" if profiles else ""))
        sok, strict_log, sc, stodo = run_strict_gate(root, builder, "update", profiles, False, local_repository(extra, env))
        for t in stodo:
            say(f"  TODO {t}")
        if sc:
            ok = builder.verify("update-aligned") == 0
        ok = ok and sok
    say(f"[update] {'build OK' if ok else 'BUILD/TESTS FAILED'}")
    if not ok:
        show_errors(strict_log if strict_log and strict_log.exists() else log_dir / "update-build.log")
        return 1
    if a.smoke_test != "off" and info["tool"] == "maven":
        say("[update] context smoke test: does every application context start?")
        profiles = [x for x in re.split(r"[,\s]+", a.smoke_profiles or "") if x]
        smoke_ok, _, stodo = run_context_smoke(root, builder, "update", profiles, False)
        for t in stodo:
            say(f"  TODO {t}")
        if smoke_ok is False:
            say("[update] the application context does not start")
            return 1
    return 0


# --------------------------------------------------------------------------- #
# catchup: a branch that was migrated (partly) by hand - find what is done and do the rest in place
# --------------------------------------------------------------------------- #
STEP_OPEN = ("missing", "partial")
JAKARTA_RX = re.compile(r"\bjakarta\.(?:" + EE[3:-1] + r")\b")


@dataclass
class ProgressStep:
    key: str            # a stage key (see plan_stages) or "fixes"
    title: str
    status: str         # done | partial | missing | n/a
    evidence: list = field(default_factory=list)


def _vt(v: str | None) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


_COMMENT_LINE = re.compile(r"^\s*(?:<!--|//|/\*|\*|#)")


def _hits(pre: dict, *ids: str, comments: bool = False) -> list:
    """Scanner hits of these rules; commented-out lines (e.g. the tool's own TODO(spring-migrate) notes) only with comments=True."""
    return [h for i in ids for h in pre["findings"][i].hits if bool(_COMMENT_LINE.match(h[2])) == comments]


def _where(hits: list, n: int = 3) -> str:
    files = sorted({f"{h[0]}:{h[1]}" for h in hits})
    return ", ".join(files[:n]) + (f" (+{len(files) - n} more)" if len(files) > n else "")


def preview_fixes(root: Path, boot_line: str, java: int, openjpa_branch: bool, trailing_slash: bool = True,
                  openjpa_semantics: bool = True, missing_refs: str | None = None) -> list[str] | None:
    """What the idempotent post-fixers of this version would change on HEAD - run on a temporary git worktree, the
    project's own checkout is not touched. None when the project is not a git repository."""
    if git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        return None
    tmp = Path(tempfile.mkdtemp(prefix="spring-migrate-preview-"))
    wt = tmp / "worktree"
    try:
        git(root, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
        if openjpa_branch:
            changes, _ = migrate_openjpa(wt, semantics=openjpa_semantics, missing_refs=missing_refs)
        else:
            changes, _ = run_fixers(wt, java, boot_line, migration_base(wt), trailing_slash=trailing_slash,
                                    stage_rev=git(wt, "rev-parse", "HEAD").strip(), openjpa_semantics=openjpa_semantics,
                                    missing_refs=missing_refs)
        return changes
    finally:
        git(root, "worktree", "remove", "--force", str(wt), check=False)
        git(root, "worktree", "prune", check=False)
        shutil.rmtree(tmp, ignore_errors=True)


def assess_progress(root: Path, target: str, boot_version: str | None, java: int = 17, preview: bool = True,
                    openjpa_semantics: bool = True, missing_refs: str | None = None, latest_27: str | None = None) -> list[ProgressStep]:
    """Which migration steps a branch already has, has partly, or still misses - with the evidence for each."""
    pre = scan(root)
    bv = boot_version or pre["info"]["boot_version"] or ""
    v = _vt(bv)
    major, minor = v[0], (v[1] if len(v) > 1 else 0)
    steps: list[ProgressStep] = []

    latest = latest_27 or latest_patch("org.springframework.boot", "spring-boot-dependencies", "2.7", "2.7.18")
    if major >= 3:
        steps.append(ProgressStep("1-boot-2.7-latest", "Spring Boot 2.7 latest patch", "done", [f"already on Spring Boot {bv}"]))
    elif v >= _vt(latest):
        steps.append(ProgressStep("1-boot-2.7-latest", "Spring Boot 2.7 latest patch", "done", [f"Spring Boot {bv}"]))
    else:
        steps.append(ProgressStep("1-boot-2.7-latest", "Spring Boot 2.7 latest patch", "missing",
                                  [f"Spring Boot {bv or 'not detected'}, latest 2.7 is {latest}"]))

    oj_ids = ("openjpa-deps", "openjpa-persistence-xml", "openjpa-spring-adapter", "openjpa-api")
    oj_hits = _hits(pre, *oj_ids)
    oj_notes = [f"{len(n)} TODO note(s) from the conversion to review: {_where(n)}"] if (n := _hits(pre, *oj_ids, comments=True)) else []
    converted = migrated_from_openjpa(root)
    had_openjpa = bool(oj_hits) or converted or bool(original_openjpa_settings(root))
    hibernate = converted or any(re.search(r"hibernate-core|spring-boot-starter-data-jpa|org\.hibernate", read(bf) or "")
                                 for bf in build_files(root))
    title = "OpenJPA -> Hibernate"
    if not had_openjpa:
        steps.append(ProgressStep(OPENJPA_STAGE, title, "n/a", ["no OpenJPA in code, build files or the branch history"]))
    elif oj_hits and not hibernate:
        steps.append(ProgressStep(OPENJPA_STAGE, title, "missing", [f"{len(oj_hits)} OpenJPA reference(s): {_where(oj_hits)}"]))
    elif oj_hits:
        steps.append(ProgressStep(OPENJPA_STAGE, title, "partial",
                                  ["Hibernate is configured", f"{len(oj_hits)} OpenJPA reference(s) left: {_where(oj_hits)}"]))
    elif openjpa_semantics and not converted:
        steps.append(ProgressStep(OPENJPA_STAGE, title, "partial",
                                  ["no OpenJPA left", "Hibernate does not have OpenJPA's semantics yet (generated listeners, "
                                   "dynamic-update, check_nullability) - behaviour differs from OpenJPA"]))
    else:
        steps.append(ProgressStep(OPENJPA_STAGE, title, "done", ["no OpenJPA left"] + (["OpenJPA semantics generated"] if converted else [])
                                  + oj_notes))

    javax = _hits(pre, "javax-imports", "javax-deps")
    jakarta_files = sorted({rel(p, root) for p in java_sources(root) if JAKARTA_RX.search(read(p) or "")})
    title = "Spring Boot 3.5 / Spring 6 / Jakarta EE"
    if (major, minor) >= (3, 5):
        steps.append(ProgressStep("2-boot-3.5", title, "partial" if javax else "done",
                                  [f"Spring Boot {bv}"] + ([f"{len(javax)} javax.* reference(s) left: {_where(javax)}"] if javax else [])))
    elif major == 3:
        steps.append(ProgressStep("2-boot-3.5", title, "partial", [f"Spring Boot {bv} - 3.5 not reached yet"]
                                  + ([f"{len(javax)} javax.* reference(s) left: {_where(javax)}"] if javax else [])))
    elif jakarta_files:
        steps.append(ProgressStep("2-boot-3.5", title, "partial",
                                  [f"Spring Boot {bv or '?'}", f"{len(jakarta_files)} file(s) already use jakarta.*: "
                                   + ", ".join(jakarta_files[:3]) + (" ..." if len(jakarta_files) > 3 else ""),
                                   f"{len(javax)} javax.* reference(s) left"]))
    else:
        steps.append(ProgressStep("2-boot-3.5", title, "missing", [f"Spring Boot {bv or '?'}, javax.* everywhere"]))

    if target in ("4.0", "4.1"):
        steps.append(ProgressStep("3-boot-4.0", "Spring Boot 4.0 / Spring Framework 7",
                                  "done" if major >= 4 else "missing", [f"Spring Boot {bv or '?'}"]))
    if target == "4.1":
        steps.append(ProgressStep("4-boot-4.1", "Spring Boot 4.1", "done" if (major, minor) >= (4, 1) else "missing",
                                  [f"Spring Boot {bv or '?'}"]))

    oj_step = next(s for s in steps if s.key == OPENJPA_STAGE)
    openjpa_branch = major < 3 and oj_step.status in ("done", "partial") and oj_hits == []
    if major >= 3 or openjpa_branch:
        line = f"{major}.{minor}" if f"{major}.{minor}" in ("3.5", "4.0", "4.1") else ("3.5" if major == 3 else "4.1")
        title = f"fixes of spring-migrate {__version__} the recipes do not make"
        if not preview:
            steps.append(ProgressStep("fixes", title, "partial", ["not checked (--no-preview)"]))
        else:
            changes = preview_fixes(root, "2.7" if openjpa_branch else line, java, openjpa_branch,
                                    openjpa_semantics=openjpa_semantics, missing_refs=missing_refs)
            if changes is None:
                steps.append(ProgressStep("fixes", title, "partial", ["not checked (no git repository)"]))
            else:
                steps.append(ProgressStep("fixes", title, "done" if not changes else "partial",
                                          [f"{len(changes)} change(s) open"] + changes[:5] if changes else ["nothing left to change"]))
    return steps


def render_progress(steps: list[ProgressStep], out=print):
    mark = {"done": "done   ", "partial": "PARTIAL", "missing": "MISSING", "n/a": "n/a    "}
    for i, s in enumerate(steps, 1):
        out(f"  {i}  [{mark[s.status]}] {s.title}")
        for e in s.evidence:
            out(f"         - {e}")


def choose_steps(steps: list[ProgressStep], spec: str | None, inp=input, out=print, yes: bool = False) -> list[ProgressStep]:
    """The steps to run: spec 'open' (default) / 'all' / '1,3'; without spec ask (terminal dialog)."""
    open_ = [s for s in steps if s.status in STEP_OPEN]
    pick = lambda txt: [steps[int(x) - 1] for x in re.findall(r"\d+", txt) if 0 < int(x) <= len(steps)
                        and steps[int(x) - 1].status != "n/a"]
    if spec is not None:
        return open_ if spec in ("", "open") else [s for s in steps if s.status != "n/a"] if spec == "all" else pick(spec)
    if not open_:
        return []
    default = ",".join(str(steps.index(s) + 1) for s in open_)
    ans = inp(f"\nWhich steps should run on this branch? [Enter = {default} (all open), numbers e.g. 2,4, q = quit]: ").strip()
    if ans.lower() in ("q", "quit", "n"):
        return []
    chosen = open_ if not ans else pick(ans)
    if chosen and not yes:
        ok = inp(f"Run {', '.join(s.title for s in chosen)} - in place, each step committed? [y/N]: ").strip().lower()
        if ok not in ("y", "yes", "j", "ja"):
            return []
    return chosen


def cmd_catchup(a) -> int:
    root = Path(a.path).resolve()
    env = build_env(a.java_home)
    if git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        raise MigrationError("catchup works on a git branch (it commits each step); run `git init` first")
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    dirty = bool(git(root, "status", "--porcelain").strip())
    if dirty and not a.allow_dirty and not a.plan:
        raise MigrationError("Working tree has uncommitted changes. Commit them first (each catch-up step is its own commit) "
                             "or pass --allow-dirty.")
    info = detect_build(root)
    if not info["tool"]:
        raise MigrationError("No pom.xml / build.gradle found.")
    bv = info["boot_version"]
    if (not bv or bv.startswith("${")) and info["tool"] == "maven":
        exe = str(root / "mvnw") if (root / "mvnw").exists() else "mvn"
        bv = effective_boot_version(root, exe, shlex.split(a.build_args or ""), env)
    say(f"[catchup] {root} - branch {branch}, Spring Boot {bv or 'not detected'}, target {a.target}")
    if dirty:
        say("[catchup] uncommitted changes: the check of the post-fixers looks at the last commit")
    steps = assess_progress(root, a.target, bv, a.java, preview=not a.no_preview, openjpa_semantics=not a.no_openjpa_semantics,
                            missing_refs=a.openjpa_missing_references)
    render_progress(steps)
    if a.json:
        print(json.dumps([s.__dict__ for s in steps], indent=2))
    if a.plan:
        return 0
    if not any(s.status in STEP_OPEN for s in steps) and a.steps in (None, "", "open"):
        say("[catchup] nothing open - the branch has every step of this version")
        return 0
    if a.steps is None and not sys.stdin.isatty():
        raise MigrationError("no terminal for the dialog: pass --steps open|all|1,3 (and --yes)")
    chosen = choose_steps(steps, a.steps, yes=a.yes)
    if not chosen:
        say("[catchup] nothing selected")
        return 0
    stages = [s.key for s in chosen if s.key != "fixes"]
    say(f"[catchup] running on branch {branch}: {', '.join(s.title for s in chosen)}")
    if stages:
        ma = argparse.Namespace(**vars(a))
        ma.in_place, ma.only_stages = True, stages
        ma.dry_run = ma.no_git = ma.openjpa_only = False
        ma.skip_baseline = True
        ma.openjpa, ma.no_openjpa = OPENJPA_STAGE in stages, OPENJPA_STAGE not in stages
        code = cmd_migrate(ma)
        if code != 0:
            return code
        if any(k.startswith(("2-", "3-", "4-")) for k in stages):
            return 0                  # the Boot stages run the post-fixers themselves
    if any(s.key == "fixes" for s in chosen):
        ua = argparse.Namespace(**vars(a))
        return cmd_update(ua)
    return 0



def cmd_legacy(a) -> int:
    root = Path(a.path).resolve()
    changes, todo = run_legacy_codemods(root, "all")
    for c in changes:
        say(c)
    for t in todo:
        say(f"TODO {t}")
    say(f"{len(changes)} change(s). Review with `git diff`; the result targets Boot 3.5 APIs (run `migrate` for the rest).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The CLI definition (also read by spring_migrate_web.py to build its option forms)."""
    ap = argparse.ArgumentParser(prog="spring-migrate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="read-only analysis")
    s.add_argument("path")
    s.add_argument("--out", help="write report to this file")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_scan)

    f = sub.add_parser("fix", help="run only the post-fixers")
    f.add_argument("path")
    f.add_argument("--java", type=int, choices=(17, 21), default=17)
    f.add_argument("--db2-platform", choices=("luw", "zos", "ibmi"), help="DB2 platform for the Hibernate 6 dialect (DB2Dialect = LUW, DB2zDialect, DB2iDialect); default: each DB2 dialect keeps its platform (DB2390* = z/OS, DB2400* = IBM i)")
    f.set_defaults(fn=cmd_fix)

    o = sub.add_parser("openjpa", help="run only the OpenJPA -> Hibernate conversion (no build, no git)")
    o.add_argument("path")
    o.add_argument("--openjpa-compat", choices=("code", "listeners"), help="OpenJPA -> Hibernate: 'code' (default) rewrites the code the Hibernate way (e.g. persist() after the entity is filled, @DynamicUpdate on bulk-updated entities) and generates only the compatibility Hibernate still needs; 'listeners' keeps the code and emulates OpenJPA with Hibernate listeners/settings (early persist, dynamic-update everywhere). Default: as before on this branch (.spring-migrate/state.json), else code")
    o.add_argument("--openjpa-missing-references", choices=("null", "exception"), help="OpenJPA: what a reference (@ManyToOne / owning @OneToOne) to a row that does not exist reads as. 'null' = like OpenJPA (Hibernate not-found=ignore on every reference, generated into OpenJpaSemanticsIntegrator; these references are then loaded together with their owner, not lazily), 'exception' = Hibernate's default (EntityNotFoundException on first access). Default: keep the current setting (exception for a new migration)")
    o.set_defaults(fn=cmd_openjpa)

    dp = sub.add_parser("deps", help="detect company/internal dependencies (parent, BOMs, libraries) and plan their upgrades")
    dp.add_argument("path")
    dp.add_argument("--target", choices=("3.5", "4.0", "4.1"), default="4.1")
    dp.add_argument("--internal-group", action="append", help="groupId prefix of your company artifacts (repeatable; also guessed)")
    dp.add_argument("--build-args", help='extra args for mvn, e.g. "-s /path/settings.xml" for your Artifactory')
    dp.add_argument("--java-home")
    dp.add_argument("--interactive", action="store_true", help="choose the version per Boot line for each dependency")
    dp.add_argument("--refresh-dependency-versions", action="store_true",
                    help="ask the repositories again (default: reuse a check from the last 24 h and Maven's cached version lists)")
    dp.add_argument("--out", help=f"plan file (default: next to the project, <name>-{DEP_PLAN_FILE})")
    dp.set_defaults(fn=cmd_deps)

    cu = sub.add_parser("catchup", help="a branch you migrated (partly) yourself: show which steps are done / partly done / "
                                         "missing and run the open ones on that branch (no new branch, no copy)")
    cu.add_argument("path")
    cu.add_argument("--steps", help="which steps to run without the dialog: 'open' (missing + partly done), 'all', or "
                                    "numbers from the list, e.g. '2,4'")
    cu.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    cu.add_argument("--plan", action="store_true", help="only show the assessment, change nothing")
    cu.add_argument("--no-preview", action="store_true",
                    help="do not check which post-fixes are still open (that check runs them on a temporary git worktree)")
    cu.add_argument("--json", action="store_true", help="also print the assessment as JSON")

    up = sub.add_parser("update", help="apply the fixes of this spring-migrate version to an already migrated branch")
    up.add_argument("path")
    up.add_argument("--java", type=int, choices=(17, 21), help="target Java (default: from .spring-migrate/state.json or the POM)")
    up.add_argument("--java-home")
    up.add_argument("--build-args", help='extra args for mvn/gradle, e.g. "-s /path/settings.xml"')
    up.add_argument("--db2-platform", choices=("luw", "zos", "ibmi"), help="DB2 platform for the Hibernate 6 dialect (DB2Dialect = LUW, DB2zDialect, DB2iDialect); default: from .spring-migrate/state.json, else each DB2 dialect keeps its platform (DB2390* = z/OS, DB2400* = IBM i)")
    up.add_argument("--skip-tests", action="store_true", help="only apply and commit the fixes, no build")
    up.add_argument("--openjpa-compat", choices=("code", "listeners"), help="OpenJPA -> Hibernate: 'code' (default) rewrites the code the Hibernate way (e.g. persist() after the entity is filled, @DynamicUpdate on bulk-updated entities) and generates only the compatibility Hibernate still needs; 'listeners' keeps the code and emulates OpenJPA with Hibernate listeners/settings (early persist, dynamic-update everywhere). Default: as before on this branch (.spring-migrate/state.json), else code")
    up.add_argument("--openjpa-missing-references", choices=("null", "exception"), help="OpenJPA: what a reference (@ManyToOne / owning @OneToOne) to a row that does not exist reads as. 'null' = like OpenJPA (Hibernate not-found=ignore on every reference, generated into OpenJpaSemanticsIntegrator; these references are then loaded together with their owner, not lazily), 'exception' = Hibernate's default (EntityNotFoundException on first access). Default: keep the current setting (exception for a new migration)")
    up.add_argument("--no-openjpa-semantics", action="store_true", help="do not give Hibernate OpenJPA's persist() semantics (generated listeners + hibernate.check_nullability=false): then required values must be set before persist()")
    up.add_argument("--smoke-test", choices=("auto", "off"), default="auto", help="after the build: start every application context once (a temporary @SpringBootTest) to catch missing properties/beans/profiles that only fail at startup")
    up.add_argument("--smoke-profiles", help="profiles for the context smoke test, comma-separated (e.g. a test profile with an embedded database)")
    up.add_argument("--ci-profile", action="append", help="Maven profile the project's CI verifies with (repeatable; default: read from .gitlab-ci.yml/Jenkinsfile/GitHub workflows, else a ci/strict/quality profile in the POMs)")
    up.add_argument("--no-strict-gate", action="store_true", help="do not run the project's strict verification (enforcer, quality plugins, CI profiles) after the build+tests")
    up.add_argument("--skip-frontend", action="store_true")
    up.add_argument("--format-goal")
    up.add_argument("--no-format", action="store_true")
    up.add_argument("--allow-dirty", action="store_true")
    up.add_argument("--report-dir")
    up.add_argument("--offline", action="store_true")
    up.set_defaults(fn=cmd_update)

    lg = sub.add_parser("legacy", help="run only the legacy-library codemods (Netflix, legacy OAuth2, id pinning, JPQL ...)")
    lg.add_argument("path")
    lg.add_argument("--offline", action="store_true")
    lg.set_defaults(fn=cmd_legacy)

    m = sub.add_parser("migrate", help="staged migration on a new git branch")
    m.add_argument("path")
    m.add_argument("--target", choices=("3.5", "4.0", "4.1"), default="4.1",
                   help="final Boot line (default 4.1, the longest-supported line; 3.5 is end-of-life for OSS)")
    m.add_argument("--java", type=int, choices=(17, 21), default=17, help="target Java level (default 17)")
    m.add_argument("--java-home", help="JDK 17+ to run the build with")
    m.add_argument("--dry-run", action="store_true", help="produce rewrite.patch only; modify nothing")
    m.add_argument("--skip-tests", action="store_true", help="skip build/test gates between stages")
    m.add_argument("--skip-baseline", action="store_true", help="skip build+tests on the original code")
    m.add_argument("--allow-dirty", action="store_true")
    m.add_argument("--no-git", action="store_true", help="do not branch/commit (not recommended)")
    m.add_argument("--force", action="store_true", help="continue even if scan finds blockers")
    m.add_argument("--openjpa", action="store_true", help="force the OpenJPA -> Hibernate stage even if detection finds nothing")
    m.add_argument("--no-openjpa", action="store_true", help="skip the OpenJPA -> Hibernate stage")
    m.add_argument("--openjpa-compat", choices=("code", "listeners"), help="OpenJPA -> Hibernate: 'code' (default) rewrites the code the Hibernate way (e.g. persist() after the entity is filled, @DynamicUpdate on bulk-updated entities) and generates only the compatibility Hibernate still needs; 'listeners' keeps the code and emulates OpenJPA with Hibernate listeners/settings (early persist, dynamic-update everywhere). Default: as before on this branch (.spring-migrate/state.json), else code")
    m.add_argument("--openjpa-missing-references", choices=("null", "exception"), help="OpenJPA: what a reference (@ManyToOne / owning @OneToOne) to a row that does not exist reads as. 'null' = like OpenJPA (Hibernate not-found=ignore on every reference, generated into OpenJpaSemanticsIntegrator; these references are then loaded together with their owner, not lazily), 'exception' = Hibernate's default (EntityNotFoundException on first access). Default: keep the current setting (exception for a new migration)")
    m.add_argument("--no-openjpa-semantics", action="store_true", help="do not give Hibernate OpenJPA's persist() semantics (generated listeners + hibernate.check_nullability=false): then required values must be set before persist()")
    m.add_argument("--openjpa-only", action="store_true",
                   help="ONLY migrate OpenJPA -> Hibernate (5.6, javax) on the current Spring Boot 2.x - no Spring Boot upgrade; "
                        "branch migrate/openjpa-to-hibernate, same build gates/checks. Run `migrate` later for the Boot upgrade")
    m.add_argument("--retries", type=int, default=2, help="retries per stage on repository/download failures (default 2)")
    m.add_argument("--build-args", help='extra args for mvn/gradle, e.g. "-s /path/settings.xml -Pci"')
    m.add_argument("--report-dir", help="where to write report/logs (default: next to the project)")
    m.add_argument("--rewrite-spring-version", default="RELEASE", help="rewrite-spring version (pin for reproducible runs)")
    m.add_argument("--rewrite-plugin-version", help="rewrite-maven-plugin version (default: latest)")
    m.add_argument("--format-goal", help="formatter run on the changed files before each stage commit "
                                        "(default: spotless:apply / spotlessApply, if the build configures Spotless)")
    m.add_argument("--no-format", action="store_true", help="do not run the formatter after each stage")
    m.add_argument("--skip-frontend", action="store_true",
                   help="skip frontend-maven-plugin (npm/yarn/pnpm, node install) in every build, e.g. when npm cannot reach its registry here")
    m.add_argument("--rewrite-frontend", action="store_true",
                   help="also run frontend builds during the OpenRewrite step (skipped there by default; OpenRewrite does not need them)")
    m.add_argument("--rewrite-args", help='extra Maven/Gradle args for the OpenRewrite step only, e.g. "-Dexec.skip -Ddocker.skip"')
    m.add_argument("--rewrite-no-fork", action="store_true",
                   help="do not build before rewriting (rewrite:runNoFork) - for builds whose plugins fail outside CI; "
                        "code that uses generated sources then gets less precise recipes")
    m.add_argument("--extra-recipe", action="append", help="additional OpenRewrite recipe name to run in the last stage (repeatable)")
    m.add_argument("--no-legacy", action="store_true", help="skip the legacy-library codemods (Netflix, legacy OAuth2, id pinning, ...)")
    m.add_argument("--db2-platform", choices=("luw", "zos", "ibmi"), help="DB2 platform for the Hibernate 6 dialect (DB2Dialect = LUW, DB2zDialect, DB2iDialect); default: each DB2 dialect keeps its platform (DB2390* = z/OS, DB2400* = IBM i)")
    m.add_argument("--no-trailing-slash-compat", action="store_true", help="do not add the trailing-slash compatibility filter")
    m.add_argument("--smoke-test", choices=("auto", "off"), default="auto", help="after the build: start every application context once (a temporary @SpringBootTest) to catch missing properties/beans/profiles that only fail at startup")
    m.add_argument("--smoke-profiles", help="profiles for the context smoke test, comma-separated (e.g. a test profile with an embedded database)")
    m.add_argument("--ci-profile", action="append", help="Maven profile the project's CI verifies with (repeatable; default: read from .gitlab-ci.yml/Jenkinsfile/GitHub workflows, else a ci/strict/quality profile in the POMs)")
    m.add_argument("--no-strict-gate", action="store_true", help="do not run the project's strict verification (enforcer, quality plugins, CI profiles) after the build+tests")
    m.add_argument("--no-properties-migrator", action="store_true", help="do not run tests with spring-boot-properties-migrator")
    m.add_argument("--dependency-plan", help=f"use this {DEP_PLAN_FILE} (from `deps` or a previous run) instead of detecting")
    m.add_argument("--internal-group", action="append", help="groupId prefix of your company artifacts (repeatable; also guessed)")
    m.add_argument("--interactive", action="store_true", help="choose company dependency versions per Boot line interactively")
    m.add_argument("--no-dependency-detection", action="store_true", help="do not look for company parent/BOM/library upgrades")
    m.add_argument("--refresh-dependency-versions", action="store_true",
                   help="ask the repositories again (default: reuse a check from the last 24 h and Maven's cached version lists)")
    for sp_ in (m, up, dp):
        sp_.add_argument("--idle-timeout", type=float, metavar="MINUTES",
                         help=f"stop a build (or OpenRewrite) that writes no output and uses no CPU for this long - a hung "
                              f"test or download - after printing the JVMs' thread dumps into its log; one that keeps "
                              f"computing gets {IDLE_BUSY_FACTOR} times as long (default {IDLE_TIMEOUT // 60}; the context "
                              f"smoke test: at most {SMOKE_IDLE_TIMEOUT // 60}; 0 = never)")
        sp_.add_argument("--build-timeout", type=float, metavar="MINUTES",
                         help="stop any single build that runs longer than this (default: no limit)")
        sp_.add_argument("--live", action="store_true",
                         help="show the output of the running build (Maven, OpenRewrite, tests) on the console as it "
                              "comes, indented with '| ' (it is always written to the logs folder of the report)")
    # catchup takes migrate's options (it runs migrate's stages in place) - except the ones that make no sense there
    for act in m._actions:
        if act.dest not in ("help", "path", "dry_run", "no_git", "openjpa_only", "skip_baseline", "openjpa", "no_openjpa", "json"):
            cu._add_action(act)
    cu.set_defaults(fn=cmd_catchup)
    m.add_argument("--offline", action="store_true", help="do not query Maven Central / SDKMAN for latest versions (use built-in ones)")
    m.set_defaults(fn=cmd_migrate)

    return ap


def _interrupt_on_signals() -> dict:
    """SIGTERM (the dashboard's cancel, `kill`) and SIGHUP (terminal closed) end the run as Ctrl+C does: the running build
    is in a process group of its own and is stopped by run(), not left running on its own."""
    import signal

    def stop(signum, frame):
        raise KeyboardInterrupt()
    old = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, stop)
            except (ValueError, OSError):       # not the main thread
                pass
    return old


def main(argv=None) -> int:
    import signal
    previous = _interrupt_on_signals()
    try:
        return _main(argv)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    global OFFLINE, IDLE_TIMEOUT, BUILD_TIMEOUT, LIVE_OUTPUT, _RUN_T0
    OFFLINE = getattr(a, "offline", False)
    LIVE_OUTPUT = bool(getattr(a, "live", False))
    _RUN_T0 = time.time()
    if getattr(a, "idle_timeout", None) is not None:
        IDLE_TIMEOUT = max(0, int(a.idle_timeout * 60))
    if getattr(a, "build_timeout", None) is not None:
        BUILD_TIMEOUT = max(0, int(a.build_timeout * 60))
    try:
        return a.fn(a)
    except MigrationError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt as e:
        tb = e.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        print(f"interrupted (in {_stack_where(tb.tb_frame) if tb else '?'})", file=sys.stderr)
        return 130


_isolate_fixer_errors()

if __name__ == "__main__":
    sys.exit(main())
