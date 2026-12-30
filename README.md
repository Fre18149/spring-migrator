# spring-migrate

Staged, **local-only** migration of a Spring Boot **2.7.x** project to **3.5**, **4.0** and **4.1**.
It drives [OpenRewrite](https://docs.openrewrite.org) (the standard engine for Spring upgrades), and adds what OpenRewrite
does not do: codemods for removed libraries (Netflix OSS, legacy spring-security-oauth2, OpenJPA), behaviour-preserving
fixes (ID generation, trailing slashes, token formats), repairs for things the recipes get wrong, and build/test gates
between stages.

**Your code never leaves your machine.** Nothing is uploaded. Network traffic is Maven/Gradle downloading recipes and
dependencies from the repositories your build already uses, plus version lookups (`maven-metadata.xml` on Maven Central,
the SDKMAN version list) to pick the latest patch releases. `--offline` skips the lookups and uses built-in versions.

## Requirements
Python 3.9+ (stdlib only) - JDK 17+ (21 is fine) - Maven (or `./mvnw`) or Gradle (or `./gradlew`) - git.

## Recommended workflow
```bash
# 1. Read-only analysis. Start here.
python3 spring_migrate.py scan /path/to/project --out scan.md

# 2. Preview the OpenRewrite part as a patch (modifies nothing)
python3 spring_migrate.py migrate /path/to/project --dry-run

# 3. Real run: new branch, one commit per stage, build+tests after each stage
python3 spring_migrate.py migrate /path/to/project \
        --build-args "-s /path/to/corporate-settings.xml"      # optional: your Artifactory/Nexus mirror
```
The project must be a git repo with a clean tree. Run it on a copy/clone first. The default target is **4.1**
(`--target 3.5|4.0|4.1`).

## Updating an already migrated branch
Every migration commits `.spring-migrate/state.json` (tool version, target, Java, Boot line reached, the options that
matter - no paths or credentials). When a newer spring-migrate fixes something, apply it to the existing branch
instead of migrating again:
```bash
python3 spring_migrate.py update /path/to/migrated-project --build-args "-s settings.xml"
```
`update` prints what changed since the version the branch was migrated with (`CHANGELOG` in the script), runs this
version's post-fixers for the Boot line the branch is on (they are idempotent: what is already right stays as it is),
formats the changed files, commits them as one `spring-migrate update <old> -> <new>` commit, and runs the build gate
(with the compile autofix). Branches migrated before 2.1.0 have no state file; Boot and Java are then read from the
POMs. It also works on a branch whose stage stopped with a failing build. In the dashboard: **Apply tool updates** on
a finished job (runs in the same copy), or *Update a migrated branch* in the new-job dialog.

## Catching up a branch you migrated (partly) yourself

```bash
python3 spring_migrate.py catchup /path/to/project            # dialog: shows the steps, asks which to run
python3 spring_migrate.py catchup /path/to/project --plan     # only show what is done / partly done / missing
python3 spring_migrate.py catchup /path/to/project --steps open --yes   # without the dialog
```

For a branch where you started the migration by hand. `catchup` checks the branch you are on and shows each step as
**done**, **partly done**, **missing** or **not needed**, with the reason (Boot version, OpenJPA references left with
file:line, `javax.*` left or `jakarta.*` already used, ...). The last step, the tool's own fixes that the OpenRewrite
recipes do not make, is checked by running them on a temporary `git worktree` of the last commit - your checkout is not
touched by the check. The steps you pick then run **on your branch**: no new branch, no copy, one commit per step, with
the same build/test gates as `migrate` (no baseline). A partly done step runs again; recipes and fixes only change what is
still missing. `--steps` takes `open` (missing + partly done, the default in the dialog), `all`, or numbers from the
list (`2,4`); `catchup` accepts `migrate`'s options (`--target`, `--skip-tests`, `--build-args`, ...). Commit your own
work first; `--allow-dirty` runs anyway.

In the dashboard: **Catch up my own branch (in place)** → **Check branch** shows the same table with checkboxes; the
ticked steps run in the project directory itself (the copy option is off for this command).

## Web dashboard
```bash
python3 spring_migrate_web.py            # then open http://127.0.0.1:8765
python3 spring_migrate_web.py --parallel 2 --port 9000
```
A local web app around the same tool (stdlib only, no install). It runs `spring_migrate.py` for you and shows:
* **Live progress**: the percentage and a bar with one segment per planned stage, the stage it is in ("stage 3 of 5")
  and the step running now (OpenRewrite, build + tests, strict gate, code fixes ...) with its time; a timeline of the
  steps (pre-flight, baseline, company dependencies, each stage with duration and number of tool changes, retries,
  the stages still to come) and the streaming log, filterable to steps/changes or errors/TODOs
* **Build output**: the output of the running Maven/Gradle build or OpenRewrite run, as it is written (the tool's
  own log only has its progress lines); it follows each new build of the job
* **Many projects**: paste several paths, browse folders, or "find projects in a folder" (Maven/Gradle builds found
  3 levels deep, with their Boot version); each project becomes a job in a queue. Jobs run **one after the other**
  by default, or up to 4 **at the same time** (selector in the header; parallel builds share `~/.m2`)
* **Every option** of `migrate` (generated from the CLI, so it always matches), plus *Scan only* and *Company
  dependency plan* jobs. The last options are remembered in the browser
* **Work on a copy** (default): the project is copied into the dashboard's state folder, so your checkout is never
  touched. If the copy is not a git repository of its own, or has uncommitted changes, the dashboard commits a
  baseline in the copy
* **Cancel** (stops Maven/Gradle too), **Re-run / resume** (a stopped migration continues from the Boot version it
  reached, in the same copy), **Delete**
* The **report**, the **dependency plan** and the **scan** rendered in the page, and the exact command line to
  reproduce a job in a terminal

Jobs, logs and reports are kept in `~/.spring-migrate-web` (`--state-dir`) and survive restarts. The server binds to
`127.0.0.1` and refuses cross-site requests; it runs commands on your machine, so `--host 0.0.0.0` prints an access
token that every request must carry. Dependency questions (`--interactive`) need a terminal; in the dashboard,
review the plan, edit `dependency-plan.json` and pass it with the *dependency-plan* option.

## What `migrate` does
| Stage | Action |
|---|---|
| preflight | JDK check, clean-tree check, scan. Stops only on findings that are still manual *and* blockers (`--force` to continue) |
| baseline | build + tests on the original code, so old failures are not blamed on the migration (`--skip-baseline`) |
| 1 | 2.7.x -> latest 2.7.x (safe checkpoint) |
| 1b | **OpenJPA -> Hibernate** on Boot 2.7 / Hibernate 5.6 (only when OpenJPA is detected) |
| 2 | legacy-library codemods, then Boot 3.5: Spring 6, Jakarta EE 10, Security 6, Hibernate 6, Java 17/21, JUnit 4->5 |
| 3 | Boot 4.0: Spring 7, modular starters, Security 7 |
| 4 | Boot 4.1: version bump to the latest 4.1.x + `SpringBootProperties_4_1` (OpenRewrite has no 4.1 upgrade recipe) |

After every stage the changes are **committed first**, then build+tests run **with `spring-boot-properties-migrator`
on the classpath**. Renames it reports are applied to your `application*.properties|yml`, committed, and the build is
re-run without it. If a stage fails, your fixes show up as a separate diff on top; re-run the same command to
**resume** (it detects the current Boot version). After the last stage the runtime classpath is scanned for jars declared in your
build that still reference only `javax.*` EE types (typically internal libraries); they are listed in the report.

## What is automated
**By OpenRewrite** (`UpgradeSpringBoot_3_5` already contains these): Springfox -> springdoc (annotations, Docket ->
`springdoc.group-configs`), Sleuth -> Micrometer Tracing, PowerMock -> Mockito, HttpClient 4 -> 5, Hibernate 5 type
mappings -> hypersistence-utils, version-specific dialects, `WebMvcConfigurerAdapter`, `ListenableFuture`,
`getRawStatusCode`, Spring Cloud 2025, Security DSL, `javax` -> `jakarta`, property renames.

**By this tool**, before the 3.5 recipes (result still compiles on 2.7, because the rewrite plugin compiles first):
* **Hystrix -> Resilience4j**: `@HystrixCommand` -> `@CircuitBreaker` (commandKey/method name, fallback gets the
  `Throwable` parameter Resilience4j requires), `@HystrixProperty`/`hystrix.command.*` settings ->
  `resilience4j.*`, `ignoreExceptions`, Feign circuit breaker flag; starter swap (+ Spring Cloud BOM if missing).
  `HystrixCommand` subclasses become plain classes whose `execute()` runs `run()` through a Resilience4j
  `CircuitBreaker` (per command key, Hystrix's defaults or the `Setter().withCircuitBreaker*()` values) and falls back to
  `getFallback()`; `queue()` is kept when the project calls it, abstract command bases keep working for their
  subclasses. `HystrixRequestContext` set-up/shutdown and javanica `@CacheResult`/`@CacheRemove`/`@CacheKey` are removed
* **Ribbon -> Spring Cloud LoadBalancer**: `@RibbonClient(s)`, `RandomRule`/`RoundRobinRule` beans ->
  `ReactorLoadBalancer` beans, `<client>.ribbon.listOfServers` -> `spring.cloud.discovery.client.simple.instances`
  (`https` when `IsSecure`); retries -> `spring.cloud.loadbalancer[.clients.<name>].retry.*`, connect/read timeouts and
  pool sizes -> OpenFeign (or the Gateway MVC HTTP client), `ServerListRefreshInterval` -> cache TTL, eager-load
  clients; `NFLoadBalancerRuleClassName: RandomRule` -> a generated `@LoadBalancerClients` configuration, the other
  built-in rules -> round robin (the default). Settings nothing reads any more are removed and listed
* **Zuul -> Spring Cloud Gateway MVC** (servlet, like Zuul 1): `zuul.routes.*` (path/url/serviceId, `zuul.prefix`) ->
  `spring.cloud.gateway.server.webmvc.routes` with `StripPrefix` and Zuul's default sensitive-header stripping;
  host timeouts -> the Gateway MVC HTTP client, `zuul.add-host-header` -> a `PreserveHostHeader` filter per route
* **Legacy OAuth2 resource server** -> `oauth2ResourceServer` `SecurityFilterChain` (your rules kept): JWK set URI,
  PEM public key, HMAC key (generates a `JwtDecoder`), `token-info-uri` -> opaque-token introspection, `resourceId` ->
  `audiences`, a `JwtAuthenticationConverter` that keeps the legacy `authorities` claim, `#oauth2.hasScope(...)` ->
  `hasAuthority('SCOPE_...')`
* **Legacy OAuth2 client**: `@EnableOAuth2Sso` -> `oauth2Login()` (also added to the only security chain when the SSO
  class had no `configure(HttpSecurity)`), `security.oauth2.client.*` -> `spring.security.oauth2.client.registration/provider.*`.
  `OAuth2RestTemplate` beans -> a `RestTemplate` with `OAuth2ClientHttpRequestInterceptor`: the resource details beans
  become client registrations (placeholders on the legacy keys, so profiles and environment variables keep working),
  client credentials work outside web requests (`OAuth2AuthorizedClientService`), injection points get a `@Qualifier`
  when other `RestTemplate` beans exist. All or nothing per project
* **ID generation**: implicit `@GeneratedValue` (AUTO/SEQUENCE without generator) pinned to the Hibernate 5 behaviour
  (`hibernate_sequence`, increment 1; IDENTITY for MySQL-family with `new_generator_mappings=false`), so Hibernate 6 does
  not switch to `<entity>_seq` tables and collide with existing rows
* JDBC-style `?` JPQL parameters numbered (`createQuery`, `@Query`, `@NamedQuery`, `orm.xml`; native queries untouched)
* Stale pins of Boot-managed versions removed (`mockito.version`, `hibernate.version`, `lombok.version`, ...)

After the 3.5 recipes:
* **Legacy authorization server -> Spring Authorization Server**: in-memory clients -> `RegisteredClient`s (secrets,
  grants, scopes, redirect URIs, token lifetimes with the legacy defaults of 12 h / 30 days, autoApprove -> consent,
  opaque vs JWT format), the **same signing key** (HMAC secret, PEM private key in PKCS#8 or PKCS#1, or keystore; a
  key set per environment is decided at startup like the legacy converter did; persistent keys get a key id derived
  from the public key, so every instance publishes the same one) so existing resource servers keep verifying tokens, a `client_id` claim, and the **legacy endpoint paths** `/oauth/token`, `/oauth/authorize`,
  `/oauth/check_token`; a login chain when the app had none
* Trailing slashes: a `TrailingSlashCompatibilityConfig` (`UrlHandlerFilter`, ordered **before** Spring Security, so
  `/admin/` is checked as `/admin`) keeps Spring 5 matching (`--no-trailing-slash-compat` to skip)
* Fixes for OpenRewrite output: quoted values written into `.properties` (they become part of the value), the unused
  springdoc `Info` method (-> `OpenAPI` bean), `/v2/api-docs` security rules, HttpClient 5's now-checked
  `ParseException`, `spring-boot-starter-aop` dropped by the 4.0 recipe without its replacement
  `spring-boot-starter-aspectj` (would silently disable `@Aspect`/Resilience4j annotations), Authorization Server
  configurer package moved in Spring Security 7
* Boot 4: Undertow apps move to Tomcat (Boot 4 has no Undertow support): the Undertow starter and the Tomcat exclusion
  go, `server.undertow.*` settings with a Tomcat counterpart are carried over (worker threads, access log, URI
  encoding, parameter count, idle timeout); versions Boot 4 no longer manages (e.g. `spring-retry` without the Spring
  Cloud BOM) are pinned to the version Boot 3.5 used and reported with their successor, so Maven can still read the
  build
* **Spring Security 6 authorizes error and forward dispatches** (Security 5 only checked the request itself): an error
  of a `permitAll` endpoint (anonymous 400/404/500) turned into an empty 401, and a controller's forward to a JSP view
  asked for a login. Rules written for Security 5 get `dispatcherTypeMatchers(DispatcherType.FORWARD,
  DispatcherType.ERROR).permitAll()` as their first rule, the Spring Security migration guide's way back (only the error
  page and views of already authorized requests are reached that way). MockMvc tests cannot see the difference - they
  make no error dispatch. A rule set passed as a method reference is reported
* **CSRF with `CookieCsrfTokenRepository`** (JavaScript clients send the `XSRF-TOKEN` cookie back as `X-XSRF-TOKEN`):
  Spring Security 6 sets the cookie only once something reads the token and accepts only masked tokens, so the clients'
  POSTs got 403. The configuration gets Security 5's handling back (`CsrfTokenRequestAttributeHandler` without request
  attribute name - the migration guide's opt-out) through a generated `security5CsrfTokenHandler()` method
* **Logins made in code stay in the session**: Spring Security 6 no longer saves the `SecurityContext` at the end of a
  request - only its own login filters save the login. Code that logs users in itself
  (`SecurityContextHolder.getContext().setAuthentication(...)` in a controller or service, custom
  `AbstractAuthenticationProcessingFilter` subclasses) lost the login with the next request (no session cookie, then
  401). When the project has such code, every security filter chain with a session (not `STATELESS`) gets
  `securityContext(securityContext -> securityContext.requireExplicitSave(false))`, the migration guide's opt-out.
  Token filters that authenticate every request, scheduled jobs and logouts do not count
* **Parameter names for Spring Framework 6.1+**: Spring no longer reads parameter names from the debug information
  of the class files. Compiled without javac's `-parameters`, injection by parameter name fails at startup
  (`NoUniqueBeanDefinitionException`), `@RequestParam`/`@PathVariable` without a name answer 500, SpEL `#name` in
  `@Cacheable`/`@PreAuthorize` and `:name` in `@Query` without `@Param` stop working. Boot's starter parent sets the
  flag; Maven builds on a company parent or the Boot BOM get `maven.compiler.parameters=true` in the top POM (and in
  modules that do not inherit it), checked against the effective POM. A compiler plugin older than 3.6.2 or a
  configuration that switches `parameters` off is reported
* **JSON as with Jackson 2 on Boot 4**: Boot 4 reads and writes JSON with Jackson 3, which sorts properties
  alphabetically, writes `Date`/`Calendar` with `Z` instead of `+00:00`, rejects `null` for primitives and trailing
  content (400), names acronym and lower-case accessors by the JavaBeans rules (`getURL()` is `URL` instead of `url`,
  Lombok's `sVNummer` is `SVNummer`, `getxValue()` is no property any more - values clients send are dropped) and writes
  `Locale` as language tag (`de-DE` instead of `de_DE`). Applications with Boot's JSON support get
  `spring.jackson.use-jackson2-defaults=true`; where the code has such accessors or `Locale` properties, a generated
  `Jackson2JsonConfiguration` keeps Jackson 2's names (getters, setters and builders) and `Locale` format
* httptrace -> httpexchanges (classes, `management.trace.http.*`, endpoint exposure)
* Hibernate 5 settings: version-specific dialects -> generic, `new_generator_mappings` removed
* Hibernate 7.4 (Boot 4): paged queries with a collection fetch join (repository methods with a `Pageable`/`Limit`,
  `setFirstResult`/`setMaxResults`, paged named queries) get the hint `hibernate.query.plan.cacheable=false` - on
  7.4.15 such a query returned every row once the same query had run without paging
* **Existing rows keep their format** (when the migration starts on `javax.persistence`, i.e. Hibernate 5 or OpenJPA
  wrote the data): Hibernate 6/7 map booleans to `BOOLEAN` on DB2 11+ (the existing columns are `SMALLINT` 1/0, so
  `ddl-auto=validate` fails and queries compare them with `true`/`false`), bind `Instant` in UTC and normalize
  `OffsetDateTime`/`ZonedDateTime` to UTC (Hibernate 5 used the JVM time zone - on databases without time zone types,
  such as DB2, new rows would be shifted against the existing ones by the zone offset), expect `NUMERIC(21)` for
  `Duration` (Hibernate 5: `BIGINT` nanoseconds) and refuse to start with `Byte[]`/`Character[]` attributes.
  Hibernate's own settings for the old mapping go into `hibernate.properties`:
  `hibernate.type.preferred_boolean_jdbc_type=SMALLINT` (DB2 only; when your DDL declares `BOOLEAN` columns it is
  reported instead), `hibernate.type.preferred_instant_jdbc_type=TIMESTAMP`, `hibernate.timezone.default_storage=NORMALIZE`,
  `hibernate.type.preferred_duration_jdbc_type=BIGINT`, `hibernate.type.wrapper_array_handling=LEGACY` - each only for
  attribute types your entities use, never over a setting of your own, and not again after you removed it. Ordinal
  enums need nothing (Hibernate 6 accepts the existing `INTEGER` columns)
* springdoc kept consistent: OpenRewrite moves springdoc code to 2.x packages already in the Boot 2.7 stage and only
  upgrades springdoc dependencies that carry their own version. The tool keeps code and dependency on the same line
  after every stage (1.x on Boot 2.7, 2.x on 3.5, 3.x on 4.x): artifact renames (`springdoc-openapi-ui` ->
  `springdoc-openapi-starter-webmvc-ui`, merged modules removed) also in the root's `<dependencyManagement>`,
  version properties, and a pin in the root when the version comes from a company parent/BOM
* Spring Cloud release train aligned to each Boot line (3.5 -> 2025.0, 4.0/4.1 -> 2025.1, latest patch)
* Containers and CI: deprecated `openjdk`/`adoptopenjdk` images -> `eclipse-temurin`, `maven:*-openjdk-11` images,
  Jenkins `jdk` tools, GitLab/Travis/Azure/Bitbucket/CircleCI pins, `.sdkmanrc` (resolved via SDKMAN), `.tool-versions`,
  GitHub Actions, `.java-version`, Dockerfile tags
* Maven wrapper < 3.6.3 and Gradle wrapper below the Boot minimum bumped
* Third-party: MapStruct < 1.5.5, Lombok pinned in `annotationProcessorPaths`, Querydsl `jakarta` classifier

## Multi-module builds
Point the tool at the **root** (aggregator) project; all modules are migrated together, in one branch, with one build
gate per stage over the whole reactor:
* OpenRewrite runs over every module; the codemods work per module (Hystrix in one module only changes that module's
  POM, config and code; Resilience4j/AOP starters go only where the code needs them).
* Versions managed in the root's `<dependencyManagement>` are cleaned up when a library is replaced, and a BOM that a
  module needs (e.g. Spring Cloud) is added once, to the top of the build, instead of to each module.
* Every Spring Boot application module gets its own trailing-slash filter, but only web modules.
* The build's own modules (the root as `<parent>` of the children, sibling modules as dependencies) are never treated
  as libraries to upgrade from your repository; a company parent or BOM above the root still is.
* If the children only inherit Boot through the root, the Boot version is read from the modules that resolve it.

If your company parent POM is a project of its own, with the applications in separate repositories: migrate the
parent first and release it. Then migrate the applications (several at once in the dashboard): the dependency check
finds the released parent version that is built for each Boot line and moves them to it.

## Company parents, BOMs and internal libraries (Artifactory / Nexus)
OpenRewrite only upgrades `spring-boot-starter-parent` and libraries it knows. A **company parent POM** that inherits
from Boot, an internal **BOM**, or **internal starters** built against Boot 2 are left alone. The last case is the worst:
a Boot 2 starter registered via `spring.factories` is silently ignored by Boot 3, so nothing fails to compile and its
beans just vanish.

`migrate` handles this automatically (Maven):
1. It resolves through **your own Maven and settings**, so pass your Artifactory settings as usual:
   `--build-args "-s /path/to/settings.xml"`. Mirrors, credentials and encrypted passwords work because Maven does the
   downloading. The Boot version is read through the parent chain when it is not in your POM.
2. For every parent, imported BOM and explicitly versioned dependency (Spring itself excluded), it downloads the
   version list and the newest release of each major, and classifies each by **what it was built against**: the Boot
   version in its parent chain, the Spring version of its dependencies, `javax` vs `jakarta` references in the bytecode,
   and whether auto-configuration is registered via `spring.factories` or `AutoConfiguration.imports`.
3. It picks, per stage, the newest version built for that Boot line (never past `--target`). The versions are applied
   after that stage's recipes and before its build gate, including versions held in a `<properties>` entry.
4. The plan is written to `dependency-plan.json` in the report directory and shown in the report. Libraries with no
   Spring coupling are left alone; libraries with **no compatible release** are listed as a TODO (they need a new
   release of that library).

**OpenJPA and Hibernate in your libraries.** OpenJPA and Hibernate themselves are not planned here (the OpenJPA stage
removes OpenJPA, Boot manages Hibernate), but libraries that use them are:
* a version that still needs OpenJPA (an `org.apache.openjpa` dependency, OpenJPA API calls, or entities enhanced by the
  OpenJPA enhancer) is never chosen, because the migration removes OpenJPA;
* if OpenJPA only comes in through such a library, the OpenJPA -> Hibernate stage is added automatically, and the plan
  gets a **"Boot 2.7 + Hibernate"** column: the library's javax/Hibernate 5 build, applied in that stage so the switch
  is tested on its own commit before the Jakarta jump;
* the Hibernate version a library was built for is shown; a library built for Hibernate 5/6 that calls Hibernate APIs
  is flagged on the Boot 4 lines (Boot 4 ships Hibernate 7).

**When the new parent/BOM manages less.** A newer company parent often drops versions the old one managed (typically
javax-era tools). Before a parent/BOM is moved, the tool records the build's effective versions; afterwards it asks
Maven which versions are now missing and pins the previous one where it is used (in the dependency, or inside the
plugin's `<dependencies>`), listed as a TODO in the report.

**JAXB / JAX-WS code generation** moves to the Jakarta tool chain on Boot 3+: `org.jvnet.jaxb2_commons:jaxb2-basics*`
-> `org.jvnet.jaxb:jaxb-plugins(-runtime)` 4.x (`jaxb2-value-constructor` is part of it), `maven-jaxb2-plugin` ->
`org.jvnet.jaxb:jaxb-maven-plugin` 4.x, `jaxws-maven-plugin` -> `com.sun.xml.ws:jaxws-maven-plugin` 4.x; Java code
`org.jvnet.jaxb2_commons.*` -> `org.jvnet.jaxb.*` (`ToString2` -> `ToString`, ...); `.xjb` bindings to the Jakarta
namespace (version 3.0; the XJC extension namespace `http://java.sun.com/xml/ns/jaxb/xjc` stays), JAX-WS binding files to `https://jakarta.ee/xml/ns/jaxws`.

To choose yourself:
```bash
# detect and review (or answer per dependency with --interactive), then edit the "upgrades" per Boot line
python3 spring_migrate.py deps /path/to/project --build-args "-s settings.xml" --out plan.json [--interactive]
python3 spring_migrate.py migrate /path/to/project --build-args "-s settings.xml" --dependency-plan plan.json
```
`migrate --interactive` asks the same questions inline. `--internal-group com.acme` marks your groupIds in the report
(they are also guessed from the project's groupId and from non-public groups); `--no-dependency-detection` turns it off.

Plan entries look like this (Gradle projects: write it by hand; it is applied to `group:artifact:version` strings):
```json
{"target": "4.1", "dependencies": [
  {"coordinate": "com.acme.platform:acme-parent", "kind": "parent", "current": "1.4.0",
   "upgrades": {"3.5": "2.1.0", "4.0": "3.0.0", "4.1": "3.0.0"}}]}
```
(`"2.7-hibernate"` is the key for the OpenJPA stage.)

## Compile errors fixed from the build log

Some API changes depend on types only the compiler knows. When a stage's (or `update`'s) build fails, the tool reads javac's
errors (English or German) and applies the fixes that have exactly one safe form, then builds again (up to 4 rounds,
one commit each):

| Error | Fix |
|---|---|
| `LocalDateTime cannot be converted to Date` (Spring Batch 5 `JobExecution`/`StepExecution` times) | `Date.from(x.atZone(ZoneId.systemDefault()).toInstant())` |
| `getTime()` not found on a `LocalDateTime` | `x.atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()` |
| `HttpStatusCode cannot be converted to HttpStatus` | `HttpStatus.valueOf(x.value())` |
| `OperatorProcessor` constructor needs a `PDFStreamEngine` (PDFBox 3) | `new OperatorProcessor(Stripper.this)` |
| `getUnicodeCmap(..)` not found (FontBox 3) | `getUnicodeCmapLookup(..)`, `CmapSubtable` variable -> `CmapLookup` |
| a constructor now needs the `EntityManager` (e.g. a company Querydsl provider bean) | `@PersistenceContext EntityManager` field, passed in |
| `case label is dominated` | the unreachable arm is removed |
| `PDDocument.load(..)` not found (PDFBox 3) | `Loader.loadPDF(..)` (`InputStream` via `RandomAccessReadBuffer`) |
| `getLabels()` on `LiquibaseProperties`, `List<String> -> String` | `getLabelFilter()`, `StringUtils.collectionToCommaDelimitedString(..)` |
| `Timestamp cannot be converted to LocalDateTime` | `Timestamp.valueOf(x)` -> `x`, else `.toLocalDateTime()` |
| `exception X is never thrown` / `has already been caught` | the dead catch clause / multi-catch alternative is removed |
| class not found in its old package | import moved to its unique new package on the classpath |

Fixed before the build, from the source: JPQL date/time string literals compared with `LocalDate`/`LocalDateTime`/`Date`
attributes (`zr.datumVonFachlich = '0002-01-01'` -> `{d '0002-01-01'}`; Hibernate 6 refuses to compare them with strings -
the query's aliases are resolved against the entity sources, so string attributes and native queries keep their literals), `DefaultResponseErrorHandler.handleError(response, HttpStatus)` overrides
(-> `HttpStatusCode, URI, HttpMethod`), HttpClient 5 `setSSLContext`/`setSSLHostnameVerifier` (-> connection manager), and
Spring Security's X-XSS-Protection `block(true)` (-> `headerValue(ENABLED_MODE_BLOCK)`).

## What "done" means: build, strict gate, context start

A green compile is not a green migration. After every stage:

1. **Ground truth** - `clean verify` with enforcer/quality plugins skipped: does the code compile and do the tests
   pass? `clean`, because code generators (wsimport, xjc, OpenAPI) skip unchanged inputs and would leave javax-era
   output in `target/` that looks like missed conversions. Compile errors are fixed from the log where one fix is
   right (see below); generated files are never edited.
2. **Strict gate** - the project's own verification with nothing skipped: the Maven profiles its CI uses (read from
   `.gitlab-ci.yml`, `Jenkinsfile`, GitHub workflows, ...; or `--ci-profile`), enforcer rules, Checkstyle, Spotless check.
   - `RequireUpperBoundDeps`: aligned on the highest version **through the mechanism the parent uses** - its version
     property when an inherited POM manages the artifact with `${prop}` (a BOM import does not override a parent's
     literal pin), else an explicit `<dependencyManagement>` entry. Build and tests run again afterwards.
   - `BanDuplicateClasses` (an embedded container next to a separately declared API jar): an `ignoreClasses` entry
     in the rule, not a version bump.
   `--no-strict-gate` turns it off.
3. **Wiring guard** - a recipe that removes a class for one obsolete member must not take `@EntityScan`,
   `@ComponentScan`, `@Import`, `@Enable…Repositories`, ... with it: such classes are restored member-free with their
   wiring and `@Configuration`/`@Profile` annotations.

After the last stage (and after `update`), **every application context is started once** (a temporary
`@SpringBootTest`, removed afterwards; `--smoke-test off` to skip, `--smoke-profiles test` for a profile with an
embedded database). Placeholder, bean and profile problems only appear at context refresh:

- `Could not resolve placeholder 'x'`: set from your own config under another key first (e.g. the old
  `spring.batch.table-prefix` for `spring.batch.jdbc.table-prefix` - a custom prefix must win), then the configuration
  metadata default, then the framework's built-in default; otherwise a BLOCKING item. Placeholders an upgraded company
  library newly reads (old vs. new jar) are handled before the context even starts.
- `required a bean of type 'X' that could not be found`: the declarations are searched in your sources and the library
  jars. A declaration behind an inactive `@Profile` (e.g. `tomcat` - `@Profile` also applies to `@Import`-ed classes) is
  reported with the profile to activate; profiles are never activated automatically.
- Database/broker connection failures are reported as an environment problem, not a migration error.

The OpenJPA stage reports which JPA provider each profile configures (also in `scan`), translates `openjpa.*` keys in
every profile's config file, and reports any profile still on OpenJPA as BLOCKING.

## Long runs: progress, hangs and timeouts

Every stage runs at least one full `clean verify` with your tests, plus the baseline, compile-fix rounds and the strict
gate (without tests): with a 10-minute test suite a migration from 2.7 to 4.1 takes one and a half to two hours. The
builds write to `<report>/logs/`. On the console, the stages are listed at the start (`[plan]`), each stage starts with
a progress bar (`[########............] stage 3 of 5, 41 min since the start`), every build and code-fix step is
announced with its log (`  > build + tests (2-boot-3.5) - log: ...`), a line every 5 minutes says how long the running
build has taken and what it did last (module, test class, download), and each stage ends with its duration.
`--live` also shows the running build's own output on the console, indented with `| `.

- A build or OpenRewrite run that **writes nothing for 30 minutes and uses no CPU** is treated as hung (a test waiting
  on a lock, a database or a socket; a repository that accepts the connection and never answers): the JVMs print their
  thread dumps into its log (forked test JVMs' are copied in from surefire's `.dumpstream` files), the process tree is
  stopped and the stage fails, naming the last activity. One that is silent but keeps computing (OpenRewrite prints
  nothing while it applies the recipes to a large project) gets up to three times as long. `--idle-timeout MINUTES`
  changes the limit (0 = never; the context smoke test stops after at most 10 minutes), `--build-timeout MINUTES`
  limits any single build.
- A JVM that is **short of heap** also computes without printing: nearly all its time goes to garbage collection and
  it hardly gets on. Once a build has been silent for 2 minutes, its JVMs are read every minute with the JDK's
  `jstat` (their performance counters, nothing is attached). A JVM that spent 85% of a minute collecting garbage
  with its heap 90% full is stopped as out of memory, after about 3 minutes instead of 90. When OpenRewrite (which
  holds the whole project in memory) runs out of memory that way or with an `OutOfMemoryError`, the stage is run
  again once with `-Xmx` of 60% of the machine's memory (a container's limit, if lower) added to `MAVEN_OPTS`,
  for the rest of the run. It is not run again if that is not clearly more than the JVM had (its default is a
  quarter of the memory). To choose the heap yourself, set `MAVEN_OPTS=-Xmx<size>`. Gradle builds get the hint only.
- Ctrl+C, closing the terminal, `kill` and the dashboard's cancel also stop the running build.
- The tool's own steps between the builds print a line when one takes longer than 5 minutes (the function it is in);
  the Python stacks go to `logs/python-stall-stacks.log` every 10 minutes while one stalls.
- A code fix that fails on something it does not expect (a `.java` template or test fixture that is not compilable
  Java, a construct it misreads) does not end the run: its error and stack go to `logs/fixer-errors.log`, the report
  lists it under TODO with the file it stopped at, and the migration goes on without that fix. All fixes are run
  against thousands of damaged Java files in testing so that this stays the exception.
- Maven Central and SDKMAN (latest versions) are asked with a time limit; a host that does not answer is not asked again
  in the same run (`--offline` skips them). Dependency detection gives each repository request at most 5 minutes.
- The checkpoint commits skip commit hooks and signing (a hook that runs a frontend lint or a GPG passphrase prompt
  would otherwise run or wait unseen); sign or squash the migration branch afterwards as usual.
- Never walked or edited: build output and tool folders (`target`, `build`, `node_modules`, `.git`, `.m2`, `.history`,
  `.vscode`, `.idea`, ...).

If a run stops or seems stuck, the `logs/` folder of the report says where.

## Hibernate dialects (own Dialect classes, DB2 platforms)

Hibernate 6 removed the version-specific dialects (`DB2390Dialect`, `PostgreSQL95Dialect`, `Oracle12cDialect`, ...) and the
`registerHibernateType` / `supportsSequences` API. The tool converts properties, `persistence.xml` and your own dialect classes:

* `extends DB2390Dialect` -> the Hibernate 6 class (`DB2zDialect`, or the one for `--db2-platform`)
* `registerHibernateType(Types.CHAR, 1, StandardBasicTypes.STRING.getName())` -> a `resolveSqlTypeDescriptor` override
  (`if (jdbcTypeCode == Types.CHAR && precision <= 1) return jdbcTypeRegistry.getDescriptor(Types.VARCHAR);`)
* `supportsSequences()` -> dropped when `true` (the DB2 dialects have sequences), `getSequenceSupport()` with `NoSequenceSupport` when `false`
* `registerColumnType`, `registerFunction`, ... -> listed as TODO in the report

`--db2-platform luw|zos|ibmi` (on `migrate`, `update`, `fix`) picks the DB2 dialect: `luw` = `DB2Dialect`, `zos` = `DB2zDialect`,
`ibmi` = `DB2iDialect`. Without it, `DB2390*` stays on z/OS and `DB2400*` on IBM i. When the database moved, e.g. from z/OS to LUW, on an
already migrated branch: `python3 spring_migrate.py update . --db2-platform luw` (recorded in `.spring-migrate/state.json`).

## OpenJPA -> Hibernate

**Code first: Hibernate the way it is meant to be used** (`--openjpa-compat code`, the default). Code that only worked
because of how OpenJPA behaves is rewritten the Hibernate way; Hibernate is not reconfigured to keep the old code alive.
What cannot be rewritten safely is reported with file:line and the reason, and only for that the emulation below stays
generated - each `update`/`catchup` run removes it again once the code no longer needs it.

- *Early persist* - `persist()`, `save()`, `saveAndFlush()`, `saveAll()`, `saveAllAndFlush()` called before the entity is
  filled (OpenJPA wrote the values it had at flush, Hibernate writes those of the call and rejects missing NOT NULL values).
  The call is moved behind the code that fills the entity: setters and field assignments, also inside `if`/`else`, loops
  and `try`; the "get an id early" form `if (x.getId() == null) repo.save(x);` moves as a whole; entities that reference
  each other are wired first and persisted together; `saveAll(list)` waits for its elements. It stays where it is - and
  is reported - when something in between needs the entity persisted: its id is read, it is handed to another method
  (`befuelle(x)`), the session is flushed or another statement writes. Methods that persist and return an entity which
  their caller fills afterwards are reported too. Collection changes after the call are fine (Hibernate writes
  collections at flush). Once no early persist is left, `OpenJpaInsertStateListener` and
  `hibernate.check_nullability=false` are removed. A `save(x)` that Spring Data runs as `merge()` stays where it is - the
  id is assigned (and there is no `@Version` of a wrapper type), the code set it, or `x` was loaded: what the code does to
  `x` afterwards is stored by neither provider. The same outside a transaction, where `save()` commits at once.
  `Order saved = repo.save(order); saved.setNumber(n);` becomes `order.setNumber(n)` in front of the call.
- *`save()` / `merge()` of a loaded entity* - redundant in JPA (the change is written at flush), but Hibernate copies the
  entity onto itself and rebuilds its collections: a loop over one of them fails with a ConcurrentModificationException
  (OpenJPA only cascaded). Removed where the entity is provably loaded in the same transactional method and no relation
  cascades MERGE without PERSIST: `save(x)`/`merge(x)` disappear, `saveAndFlush(x)` becomes `flush()`, `return
  repo.save(x)` becomes `return x`; `merge()` of a new entity becomes `persist()`. Calls where that is not provable but
  risky (in a loop over an entity's collection, `merge()` after adding to its collections) are reported, and only while
  they exist `OpenJpaMergeEventListener` stays generated; otherwise Hibernate's documented
  `hibernate.event.merge.entity_copy_observer=allow` covers several copies of a row in one `merge()`.
- *Bulk updates* - entities changed by JPQL or native `UPDATE ... SET` get `@DynamicUpdate` (OpenJPA wrote only changed
  columns; Hibernate would overwrite the bulk-updated columns with the loaded values) - only these, not every entity.
- *`equals()` with `getClass()`* on entities -> `Hibernate.getClass(this) != Hibernate.getClass(o)` (a proxy's class is a
  subclass: an entity was not equal to its own proxy). `final` is removed from entities and their methods: Hibernate
  makes no proxies for them and loads every lazy reference to them at once (OpenJPA loaded them lazily).
- *Ids* - `em.find(X.class, 10000L)` where the id of X is `Short`/`Integer`: the literal gets the id's type, a `Long`
  variable or getter is converted (`id.shortValue()`, `(short) id`) - Hibernate throws `TypeMismatchException`, OpenJPA
  converted.
- *Order* - list associations read by position (`getXs().get(0)`, `getFirst()`, `subList`) without `@OrderBy` /
  `@OrderColumn` get `@OrderBy` (primary key): the database decides the order otherwise, and OpenJPA's SQL and
  Hibernate's return different ones. Sorting a list through `new TreeSet<>(comparator)` is reported (drops elements with
  the same key; which one stays depends on that order).
- *Provider branches* - `if (JpaUtil.isHibernateJpaProvider(..)) {A} else {B}` -> `A` (`isOpenJpa..` the other way round),
  also inside `&&`/`||` conditions, `else if` chains, `?:` and single statements; code only the OpenJPA path reached is
  dropped.
- *Fetch plans* - a fetch group added to a query (`q.unwrap(OpenJPAQuery.class).getFetchPlan().addFetchGroup("g")`) ->
  the JPA load graph hint with the entity graph of the same name (OpenJPA adds the group to the default fetch group -
  the semantics of a load graph). Several groups and single fields (`addField(X.class, "a")`) become one
  `createEntityGraph(X.class)` with all their attributes; on an `EntityManager` every query and `find()` that follows in
  the block gets the graph, up to `removeFetchGroup`/`popFetchPlan`. `@Dependent` on a `@ManyToOne`/`@ManyToMany` -> `cascade = CascadeType.REMOVE`.
- *Entity classes* - what OpenJPA's enhancer took care of: a missing no-argument constructor is added; `NULL` in the column
  of a primitive attribute reads as 0/false (the field becomes the wrapper, the accessors keep the primitive, the row keeps
  its `NULL`); `java.util.Date` attributes are plain dates after loading, not `java.sql.Timestamp`; setters of
  `orphanRemoval` collections change the managed collection instead of replacing it; collections copied from one entity to
  another are copies; an embedded object whose columns are all null is an object without values, also when its class has
  initial values or a private constructor; collections inside an embeddable get OpenJPA's table name; `char` attributes
  outside DB2 go through a converter (OpenJPA stored their number).
- *`merge()` of an object the code built itself* (request body, mapper, `new X()` + `setId`) - OpenJPA kept the columns of
  attributes that are null, Hibernate writes the nulls: generated `MergeValues.keepUnset(em, x)` keeps them.
- *Rows with a null reference* - `select k.parent from Kid k`, `order by k.parent.id` and `k.parent.name = 'x' or ...` keep the
  rows without a parent in OpenJPA (outer join), Hibernate's implicit inner join drops them: written as `left join`. A list
  of entities has one element per row (Hibernate 6/7 return each entity once): read through `getResultStream()`. Criteria
  queries likewise (`join("parent", JoinType.LEFT)`, `cb.equal(x, null)` -> `isNull`, `distinct` ordered by another value).
- *Calculated values* - `k.num * 2`, `case ... then 1 else 0 end`, `mod()`, `size()` are `Long` in OpenJPA, `Integer` in Hibernate;
  `1.5` is a `BigDecimal`, not a `Double`: the query says so (`cast(.. as long)`, `1.5BD`). `like` on a number, `{d '...'}` and
  an unused entity in the `from` clause are rewritten too.
- *Null* - `= :p` matches null where null can arrive (followed through the callers, `orElse(null)`,
  `@RequestParam(required = false)`), for entities, enums and booleans too; `em.find(X.class, id)` with an id that can be null
  returns null instead of failing.
- *Converters* - OpenJPA knows no `@Converter(autoApply = true)` and ignores `@Convert` on `String` attributes, so the columns
  hold the plain values: both are removed. To use such a converter from now on, convert the existing rows first.
- *Derived ids* - `@MapsId` without a column name gets the `@JoinColumn` of OpenJPA's key column (Hibernate's default is another
  name); an entity whose `@Id` is a relation implements `Serializable` (Hibernate does not start otherwise).
- *Calls Hibernate rejects and OpenJPA ignored* - an optimistic lock mode on an entity without `@Version` is dropped;
  `em.remove(em.find(..))` runs only when the row exists; `root.fetch(..)` in a criteria count query becomes a join or is
  skipped for the count; a result class that does not fit the query (`createQuery("select x.id ..", Integer.class)`) is replaced by a
  cast; `find()` with an `int` or `String` for a `Long` id converts it.
- *Removed entities others still refer to* - OpenJPA removes the row and leaves the references as they are, Hibernate refuses to flush
  (`TransientPropertyValueException`, `TransientObjectException`). The generated `OpenJpaRemovedReferencesListener` treats a reference
  that was not changed as one to a missing row; a reference set to a removed entity still fails, as in OpenJPA.
- *Read-only transactions* - `@Transactional(readOnly = true)` is a hint OpenJPA ignores; Hibernate never flushes there, so changes
  are lost without a message. Methods that write lose `readOnly` or get a `@Transactional` of their own; those that only read keep it.
- *References by id* - `select x.ref.id` and `group by x.ref.id` leave out rows without the reference (OpenJPA joins, Hibernate returns
  null): the join is written into JPQL and criteria queries. `deleteBy<Ref>Id(..)` after the parent was deleted finds the children
  on Boot 2.7/3.5 as well: the class gets the key column as a read-only attribute.
- *Dates in query results* - `java.util.Date` attributes selected by a query arrive as `java.sql.Date`/`Timestamp` (their `equals`,
  `toInstant()` and JSON differ): constructors, casts and repository methods that receive them store a `java.util.Date`.
- *Exceptions through Spring* - a null in a NOT NULL column or a value that is too long was a `JpaSystemException`, now it is a
  `DataIntegrityViolationException`: `catch` and `@ExceptionHandler` take both. `(SQLException) e.getCause().getCause()` ->
  `NestedExceptionUtils.getMostSpecificCause(e)`. `deleteById` of a missing row no longer throws on Spring Data 3: where the
  code handles `EmptyResultDataAccessException`, `existsById` is checked first.
- *`FlushModeType.COMMIT`* -> `AUTO`: OpenJPA's queries saw pending changes with both, unless `openjpa.IgnoreChanges` was set.
- *Native queries* - `createNativeQuery(sql, SomeBean.class)` or `Map.class` fills the object by column names through a small generated
  `NativeBeans` helper; a query for an entity that lists only some of its columns selects all of them (reported where that is
  not safe, e.g. with `distinct`).
- *Inverse one-to-one* (`mappedBy`) - `o.key is null` and `select o.id, o.key` are rewritten; Hibernate 5.6 reads the wrong column.
- *Duplicate keys* - `catch (EntityExistsException e)` also catches Hibernate's `ConstraintViolationException`.
- *Queries are found* in annotations, `orm.xml`, constants, local variables (also built with `+=` or a `StringBuilder`) and in
  calls of your own methods that run the query passed to them.
- *Lombok* - `@EqualsAndHashCode(doNotUseGetters = true)` on entities: removed (the fields of a proxy are null).
- *Tests* that expect OpenJPA's exception texts ("... but expected unique result") get the part Hibernate 5.6 and 6/7
  share ("did not return a unique result" / "found for query"); unclear ones are reported. Assertions that a lazy
  association is `null` after `clear()`/`detach()` (OpenJPA's detach) -> `Hibernate.isInitialized(..)` is false
  (Hibernate keeps an uninitialized proxy or collection there).
- *Configuration* - `openjpa.*` entries are translated where they are: pipe-separated maps (`jpaPropertyMap.base={...}`,
  a `|` missing before a line break is added), Spring XML `<prop>`/`<entry>` maps, `persistence.xml` in any layout and
  Java `put`/`setProperty` calls; settings that only steered OpenJPA (logging, enhancer, data cache, ...) are removed,
  untranslatable ones are removed with a comment saying why. `openjpa.jdbc.TransactionIsolation` ->
  `spring.datasource.hikari.transaction-isolation` (when Boot creates the pool; otherwise reported with the setter to
  call). `hibernate.ddl-auto` is not a Hibernate setting (it never took effect): `=none` becomes
  `hibernate.hbm2ddl.auto=none`, other values are commented out rather than switched on. `hibernate.ejb.interceptor`
  becomes `hibernate.session_factory.interceptor`.
- *Entity class of a proxy* - `Hibernate.getClass(x)` on Hibernate 6/7 (`EntityClasses.of(x)` only while on 5.6, where
  `Hibernate.getClass` is not generic); `createNativeQuery(sql, Long.class)` likewise only needs a helper on 5.6.

Still generated, because no code change replaces them safely, and listed in the report: deleting without nulling NOT NULL
references (no foreign keys in the database), a persist cascade onto detached entities, objects already in the session
winning for references to missing rows. `--openjpa-compat listeners`
keeps the code unchanged and emulates OpenJPA as described below.

- *Ids in `CHAR(n)` columns* - the database fills them with blanks, OpenJPA cuts these off, Hibernate does not: `find("A1")` and a foreign
  key `"A1      "` are two entities for one row, a collection stays empty after `find()`, an `@IdClass` fails. Such ids (also the parts
  of composite keys) get the generated type `TrimmedIdType`. The column type comes from `columnDefinition` or your DDL scripts; on DB2 and
  Oracle ids whose column is not in the sources get it too and are listed in the report (it does nothing on a `VARCHAR` without trailing blanks).
- *Attributes without an annotation* - OpenJPA stores a field only if its type is basic, an enum, embeddable or `Serializable`, and never
  a `final` one or a getter without a setter. Hibernate maps them all: it does not start, or looks for a column. They become `@Transient`.
- *Storage format* - `UUID`, `Instant`, `Duration`, `ZonedDateTime`, arrays and similar types are serialized Java objects in tables
  OpenJPA wrote, a `Locale` is `en_US_`: a generated converter (`SerializedAttributes`) keeps reading and writing that.
- *Names* - columns named like a keyword the database does not take (`GROUP0`; not on DB2 - there the name is quoted if the tests run on
  H2), tables of nested entities (`Outer$Inner`), the element column of a `Map` with `@MapKey(name = ..)`, `CHAR` discriminators.
- *Collections* - associations declared as `ArrayList`, `HashSet`, `TreeSet`, .. take the interface (with `@SortNatural` where sorted);
  a cast `(ArrayList<X>) x.getXs()` becomes a copy, or the interface where the code changes the collection.
- *Also* - the row of a `@SecondaryTable` is always written; the generator `uuid-hex`; `em.unwrap(Connection.class)` and
  `OpenJPAEntityManager.getConnection()` (generated `JpaConnection`: closing it leaves the connection to the `EntityManager`).

**OpenJPA's `persist()` semantics on Hibernate** (on by default, `--no-openjpa-semantics` to opt out). OpenJPA writes a
persisted entity with the values it has *at flush time*; Hibernate captures them in `persist()` (INSERT with those, then an
UPDATE) and rejects missing `nullable = false` values right there. Code that persists early (e.g. to get the id) and fills
the entity afterwards therefore breaks. The tool generates, in the module with the entities:

- `<entity package>.hibernate.OpenJpaInsertStateListener` + `OpenJpaSemanticsIntegrator` (registered through
  `META-INF/services/org.hibernate.integrator.spi.Integrator`): the pending INSERT gets the values the entity has at flush
  (one INSERT, no UPDATE); an entity persisted and removed again before the flush is never written;
- `hibernate.properties` with `hibernate.check_nullability=false` - read by Hibernate for every persistence unit (Spring Boot,
  `persistence.xml`, own `LocalContainerEntityManagerFactoryBean`); NOT NULL is then checked by the database at INSERT, as with OpenJPA.

Verified against OpenJPA 3.2 and Hibernate 5.6 / 6.6 / 7.4 with the same scenarios (fill after persist, cascaded and
explicitly persisted children, embeddables, JOINED inheritance, element collections, Bean Validation, persist + remove,
updates/deletes of existing rows unchanged). Like OpenJPA, a query on the same table (or a native query) between `persist()`
and filling the values flushes first and fails on NOT NULL. `GenerationType.IDENTITY` entities are reported: the database
creates their id in the INSERT, so Hibernate cannot defer it. The Hibernate 5.6 variant is generated in the OpenJPA stage,
the 6/7 variant from the Boot 3 stage on (and by `update` on branches that came from OpenJPA).

**Hibernate proxies (lazy placeholders).** OpenJPA had none; Hibernate loads a lazy reference as a subclass
`Entity$HibernateProxy$...` whose own fields stay null. The tool handles what it can find in code:
- `em.find(x.getClass(), id)` / `getReference` / `load` / `byId(x.getClass())` -> `EntityClasses.of(x)` (generated next to the
  listeners): otherwise "Unable to locate persister: ...$HibernateProxy$..."; `this.getClass()` stays;
- Lombok `equals` on entities with `@Getter(AccessLevel.NONE)` fields -> `PROTECTED` getters, so equals reads via getters;
- Bean Validation skips unloaded proxies (generated `TraversableResolver`, `META-INF/validation.xml`);
- a persist cascade (at `persist()` or at flush) that reaches an entity already in the database but not in the session is
  kept as a reference, like OpenJPA (generated `OpenJpaPersistEventListener`) - Hibernate throws "detached entity passed to
  persist"; `persist()` called directly on a detached entity still fails, as with OpenJPA;
- several copies of the same row in one `merge()` are merged, like OpenJPA - Hibernate throws "Multiple representations of
  the same entity";
- optional, `--openjpa-missing-references null`: a reference (`@ManyToOne`, owning `@OneToOne`) to a row that does not
  exist reads as `null`, like OpenJPA (also in `join fetch` / `left join fetch`) - Hibernate otherwise hands out a proxy
  that throws `EntityNotFoundException` on first access. Hibernate has to check the row when the owner is loaded, so these
  references are no longer lazy (more SQL when loading). The setting is kept by later runs; `exception` switches it off;
  as with OpenJPA's identity map, when the session already holds an object for that id (e.g. a `getReference(..., fakeId)`
  placeholder set earlier in the same transaction) that object is used instead of `null` (generated `OpenJpaLoadEventListener`).
  Entities with such references write only changed columns (otherwise the next UPDATE stores NULL over the key of the missing
  row), and queries by the id of the reference or by the entity use the key column (`o.custId` next to `o.cust`), so that
  they still find these rows;
- `createNativeQuery(sql, Long.class)` (or `String`, `Integer`, `BigDecimal`, ...): OpenJPA returned that type and
  converted the column (SMALLINT -> `Long`); Hibernate 5.6 only takes entity classes there ("Unknown entity:
  java.lang.Long") and, without the class, returns the JDBC type (`Short`). On Hibernate 5.6 the calls go through a
  generated `NativeQueries.create(em, sql, Long.class)` that converts like OpenJPA; the Boot 3 stage turns them back into
  `createNativeQuery(sql, Long.class)` (Hibernate 6/7 do the same as OpenJPA) and removes the helper;
- values of native queries without a result class: OpenJPA returned what the JDBC driver returns (`SMALLINT` ->
  `Integer`, `CHAR(1)` -> `String`, `BIGINT` -> `Long`), Hibernate returns `Short`, `Character` and on 5.6 `BigInteger`,
  so `(Integer) row[0]` or `(String) query.getSingleResult()` threw a `ClassCastException`. Such casts (of `Object[]`
  elements and of a native query's `getSingleResult()`, also for `@Query(nativeQuery = true)` repository methods that
  return `Object`/`Object[]`) become conversions that give the same values for both (`Objects.toString(row[3], null)`,
  `((Number) row[0]).intValue()` null-safe). On Hibernate 7, `hibernate.query.native.prefer_jdbc_datetime_types=true`
  keeps `java.sql.Timestamp`/`Date`/`Time` for date and time columns (Hibernate 7 returns `java.time` types there);
- `select distinct X ... order by Y` with `Y` not selected: OpenJPA added `Y` to the `SELECT` and dropped the repeated
  `X` values from the result (one row per `X`, in the order of its first row); Hibernate sends the query as written and
  the database rejects it (DB2 SQL0214N). Rewritten to `select X ... group by X order by min(Y)` (`max(Y)` for `desc`),
  which returns OpenJPA's rows in OpenJPA's order, also over joins and for constructor expressions; an entity select whose
  joins are all to-one just loses the `distinct` (no entity can repeat). A Spring Data `Page` method without a
  `countQuery` gets `select count(distinct X) ...`, the count Spring Data derived from the old query. Reported: entity
  selects over collection joins, queries with aggregates or `group by`, entity-valued paths;
- entities in JSON and after the transaction: OpenJPA (with its own `EntityManagerFactory`) had no open-in-view, so
  an entity left its transaction detached - unloaded lazy associations were `null` (in JSON too), changes made later in a
  controller were never written. Boot registers Hibernate's open-in-view interceptor even then, and Jackson cannot write
  Hibernate's lazy placeholders ("No serializer found for class ...ByteBuddyInterceptor", HTTP 500). The tool sets
  `spring.jpa.open-in-view=false` (unless the project sets it or registers its own `OpenEntityManagerInView*`), adds a
  `HibernateJsonConfiguration` with Jackson's Hibernate module (`jackson-datatype-hibernate5/6/7`, Jackson 3's on Boot 4;
  unloaded associations written as `null`, `@Transient` getters still written, as OpenJPA) and turns null checks of lazy
  associations in controllers into `Hibernate.isInitialized` checks (`== null`, `Objects.isNull`, `Optional.ofNullable`).
  Views (Thymeleaf, JSP, ...) that read lazy associations are listed: they need the association loaded in the service
  (`join fetch` / `@EntityGraph`);
- query parameters of another type than the attribute: OpenJPA converted the value (`Date`, `java.sql.Date`, `Timestamp`
  and `Calendar` for a `LocalDate` - cut to the day -, `Date`/`Timestamp` for a `LocalDateTime`, `Time` for a
  `LocalTime`, `LocalDateTime` for a `LocalDate`, and on Hibernate 5.6 also `Integer`/`Long`/`Short`/`BigDecimal` and
  `List<Integer>` for a `Long` attribute), Hibernate rejects it ("did not match expected type"). The tool converts the
  value where it is bound: `setParameter(...)` gets the conversion in Java (null-safe; whole-number literals become
  `5L`), a repository `@Query` gets it in the query as a Spring Data expression (`:#{#day == null ? null : ...}`, the
  method and its callers stay as they are), a derived query method (`findByObservedBefore(Date)`) is renamed to one that
  takes the attribute's type and the original becomes a `default` method that converts and delegates (callers and
  Mockito stubs keep working). Methods implemented in a `*Impl` class are left alone;
- `avg()` of an `Integer`/`Long`/`Short` attribute: OpenJPA returned the attribute's type with the fraction cut off
  (7 and 8 -> `Integer 7`), Hibernate returns `Double 7.5` - `(Integer)` casts, `createQuery(q, Integer.class)` and
  `select new Dto(..., avg(x))` fail. The tool writes `cast(avg(x) as integer|long|short)` where the result is read
  (`createQuery`, `@NamedQuery`, `orm.xml`, query constants passed to `createQuery`, repository queries), which has
  OpenJPA's type on every Hibernate version and, on DB2 (its cast cuts the fraction off), OpenJPA's value; H2 rounds
  instead (7.5 -> 8). Repository methods declared as `Integer`/`Long`/`Short` (also in `Optional`/`List`) keep their
  query: Spring Data converts Hibernate's `Double` to the declared type itself, cutting the fraction off as OpenJPA did,
  on every database. `createQuery(q, Double.class)` keeps Hibernate's value. On DB2 also in comparisons (`having`,
  subqueries): OpenJPA's `AVG` of an `INTEGER` column was a whole number there, Hibernate averages it as a double;
- fetch joins whose owner is not selected (`select count(p) from Parent p left join fetch p.children`,
  `select c.name from Child c join fetch c.parent`): OpenJPA left the whole join out of the SQL (also an inner one - a
  parent without children is still counted), Hibernate rejects the query ("the owner of the fetched association was not
  present in the select list"). The join is removed, or only `fetch` when its alias is used elsewhere. A Spring Data
  `Page` method whose `@Query` fetch-joins and has no `countQuery` gets OpenJPA's count as `countQuery` (Spring Data 2.7
  derives `count(...) ... join fetch` from it, which Hibernate rejects at startup);
- fetch joins of collections: Hibernate 5.6 returns a parent once per child row, Hibernate 6 and 7 once. Whether OpenJPA
  repeated it depends on its configuration (enhancement, DataCache - both were observed). The OpenJPA stage (and
  `--openjpa-only`) returns each parent once, as every later Hibernate does: `distinct` with the hint
  `hibernate.query.passDistinctThrough=false` (no `DISTINCT` in the SQL); the Boot 3 stage removes both again, and the
  `HINT_PASS_DISTINCT_THROUGH` / `PASS_DISTINCT_THROUGH` constants Hibernate 6 deleted from your own code;
- bulk `update`/`delete` through a to-one path (`... where c.parent.name = :n`): Hibernate 5.6 writes SQL the database
  rejects. Rewritten to `where c.id in (select c2.id from Child c2 where c2.parent.name = :n)` (composite ids are reported);
- UPDATE writes only the changed columns, like OpenJPA (dynamic-update switched on for every entity by the generated
  integrator): Hibernate otherwise writes all columns and overwrites a bulk/native update of another column made in the
  same transaction with the entity's stale value;
- `merge()` of an already managed entity only cascades, like OpenJPA (no collection rebuild, no ConcurrentModificationException); new objects the cascade reaches are swapped for their merged copy in place, so they are inserted once.

The generated classes (`OpenJpaSemanticsIntegrator`, the listeners, `HibernateProxyAwareTraversableResolver`,
`EntityClasses`) are kept up to date by every `update`/`catchup`/stage run - by their name, with or without the
"Generated by spring-migrate" line (if you removed it, it stays removed). A class that was written or changed by hand is
compared with the generated version first: the report says which OpenJPA behaviours it lacked and lists lines the tool
does not generate (the previous version stays in git history), then it is regenerated. Differences only in formatting,
comments or import order are left alone. Generated code uses normal imports.

**Only the OpenJPA -> Hibernate migration, no Spring Boot upgrade:**

```bash
python3 spring_migrate.py migrate /path/to/project --openjpa-only
```

Converts OpenJPA to Hibernate 5.6 (javax) on the project's current Spring Boot 2.x, on the branch
`migrate/openjpa-to-hibernate`, with everything `migrate` does around it: baseline build, company dependencies switched to
their Hibernate builds (dependency plan line `2.7-hibernate`), wiring guard, build + tests, strict gate, context smoke
test, JPA provider per profile, report. `update` on that branch applies the OpenJPA fixes of newer tool versions. Run
`migrate` (without the flag) on the branch later for the Boot 3/4 upgrade - the OpenJPA stage is then skipped.
(`spring_migrate.py openjpa <path>` only rewrites files: no git, no build, no checks.)
OpenRewrite has no recipe for this, so the tool does it itself, as its own stage on Boot 2.7 (Hibernate 5.6, still
`javax`) *before* the Spring 6 jump, so a persistence regression is caught on its own commit. Run it alone with
`spring_migrate.py openjpa PATH` (no build, no git).

* `persistence.xml`: provider -> Hibernate; known `openjpa.*` properties mapped, the rest commented out with the reason
* pom/Gradle: OpenJPA dependencies, enhancer plugin, `openjpa.version` removed; `spring-boot-starter-data-jpa` added
* `PersistenceProviderImpl` / `OpenJpaVendorAdapter` / `OpenJpaDialect` -> Hibernate equivalents, also a project's own
  copies of the two Spring classes; a factory that only sets the provider gets `HibernateJpaVendorAdapter` (without it Spring
  does not translate Hibernate's exceptions: no `DataIntegrityViolationException` any more). An OpenJPA dictionary in
  `setDatabasePlatform(..)` / `spring.jpa.database-platform` is removed. Subclasses of Boot's `JpaBaseConfiguration` follow
  its new signatures (3.5)
* **API**: `OpenJPAPersistence.cast(...)` -> `unwrap(Session/Query/SessionFactory.class)`; `OpenJPAEntityManager`,
  `OpenJPAQuery`, `OpenJPAEntityManagerFactory` types; `getObjectId` (-> `PersistenceUnitUtil.getIdentifier`, which like
  OpenJPA works on detached entities), `evictAll`, `persistAll/removeAll/detachAll/refreshAll`
* **Annotations**: `@DataCache` -> `@Cacheable`, `@FetchGroup(s)` -> `@NamedEntityGraph(s)`, `@Persistent` -> `@Basic`,
  `@PersistentCollection/Map` -> `@ElementCollection`, `@ReadOnly` -> `@Column(updatable = false)`, OpenJPA `@Index` ->
  `@Table(indexes = ...)`, `@Dependent/@ElementDependent` -> `orphanRemoval`, `@Externalizer`/`@Factory` -> a generated
  `AttributeConverter`, `@ForeignKey` removed
* `openjpa.*` properties set in code or `application.properties` translated; the enhancer `-javaagent` removed from
  Dockerfiles/scripts
* **IDs**: implicit `@GeneratedValue` pinned to OpenJPA's own `OPENJPA_SEQUENCE_TABLE` via `@TableGenerator` with the
  `pooled-lo` optimizer, so new ids continue after the existing ones instead of restarting at 1
* **Your own `@TableGenerator`/`@SequenceGenerator` with an allocation size above 1**: OpenJPA stores the first id of
  the next block, Hibernate's default optimizer reads the value as the last id of a block and hands out ids that already
  exist. `hibernate.id.optimizer.pooled.preferred=pooled-lo` in `hibernate.properties` reads it like OpenJPA
* Identifier naming kept as written (`PhysicalNamingStrategyStandardImpl`); where OpenJPA's **default names** differ from
  Hibernate's (element collections `ELEMENT`, maps `KEY`/`VALUE`, join columns of secondary tables, `@TableGenerator`
  defaults), the name of the existing table or column is written into the mapping
* **Embedded objects** whose columns are all null: OpenJPA loads an empty object, Hibernate null. The entity creates the
  empty object in a `@PostLoad` method (nothing is written back, the version stays)
* **Bulk JPQL updates** also set `x.version = x.version + 1`, as OpenJPA did, so optimistic locking still notices them
* **Null parameters**: `x.a = :p` with null means `IS NULL` in OpenJPA and matches nothing in Hibernate. Where the code
  passes null (`setParameter(.., null)`, a `@Nullable` parameter, a call with a literal null), the condition becomes
  `(x.a = :p or x.a is null and cast(:p as ...) is null)` (cast, because DB2 rejects an untyped `? is null`)
* **Fetch plans**: fetch size, timeouts and lock mode set on a query's fetch plan -> query hints / `setLockMode`; a fetch
  group added before `find()` -> an entity graph on that `find()`

## Frontend builds and other non-Java plugins
OpenRewrite's Maven goal first builds the project up to `process-test-classes`, which also runs every plugin bound
to those phases. For frontend-maven-plugin that means `npm install`, which can fail where npm cannot reach its
registry. The recipes only need Java sources and dependencies, so:
* frontend-maven-plugin (npm/yarn/pnpm/bun, node install, webpack/gulp/...) is **skipped during the OpenRewrite step
  by default**; the build gates still build the frontend like your normal build (`--rewrite-frontend` to keep it in
  the OpenRewrite step too)
* `--skip-frontend` skips it in every build (baseline and gates as well) for environments where npm cannot work
* `--rewrite-args "-Dexec.skip -Ddocker.skip ..."` passes extra arguments to the OpenRewrite step only, for other
  plugins that fail outside your CI
* annotation processors still built for javax crash javac ("Fatal error compiling: NoClassDefFoundError:
  javax/persistence/Entity"): Querydsl `querydsl-apt:jpa` -> `jakarta` classifier, Hibernate's metamodel generator
  (`org.hibernate` -> `org.hibernate.orm`, `hibernate-processor` on Boot 4) and `javax.persistence-api` in
  `<annotationProcessorPaths>` / plugin dependencies are moved to the Jakarta versions Boot manages
* `--rewrite-no-fork` does not build before rewriting at all (`rewrite:runNoFork`); code that uses generated sources
  then gets less precise type information

When a build fails, the tool prints the lines that explain it (npm errors, compiler errors, failing tests) before
Maven's generic ones.

## Formatting and Checkstyle
Before each stage is committed, the tool runs **`spotless:apply`** (Gradle: `spotlessApply`) on the files that stage
changed (`-DspotlessFiles=...`), with the Spotless configuration your build already has, also when it comes from a
company parent. Code the migration did not touch is never reformatted. If the build has no Spotless, this is noticed
once and skipped. `--format-goal` runs another formatter instead (e.g. `com.spotify.fmt:fmt-maven-plugin:format`,
`net.revelc.code:impsort-maven-plugin:sort`), `--no-format` turns it off.

The OpenRewrite step runs without your quality gates (`spotless.check.skip`, `checkstyle.skip`, PMD, SpotBugs, fmt,
formatter, license, enforcer, JaCoCo): it only needs compiled code, and the tool's own edits are formatted just before
the stage commit. The build gate after each stage runs all of them. OpenRewrite is retried only after
repository/download problems, and a failed OpenRewrite step leaves a clean working tree to re-run from.

The tool's own code changes insert imports in sorted position within their package group. When a build gate fails
on Checkstyle, the summary shows the violations with file:line and rule.

## What still needs a human
The tool does every mechanical step; these are design decisions or need runtime knowledge. The scanner lists each
with file:line, the report repeats them, and a leftover reference fails the stage's build gate:
* Netflix: `ZuulFilter` implementations (Gateway MVC filters are functions, not classes); Zuul's `ignored-patterns`
  (paths that must not be routed), `retryable=true` and `add-proxy-headers=false`; custom Ribbon `IRule`/`IPing`/
  `ServerList` classes; Hystrix commands that use more than `run()`/`getFallback()` (`isCircuitBreakerOpen()`, metrics,
  ...), `HystrixObservableCommand`, collapsers and custom concurrency strategies. Resilience4j does not time out
  synchronous calls and runs them on the caller's thread - Hystrix did both; add `@TimeLimiter`/`@Bulkhead` where you
  relied on it
* OAuth2: `OAuth2RestTemplate` with the `password` grant (gone from Spring Security) or calls of `OAuth2RestTemplate`-only
  API (`getAccessToken()`, `getOAuth2ClientContext()`, ...) - then no template of the project is converted; the
  `password` and `implicit` grants in the authorization server (removed from OAuth 2.1; the clients are migrated without
  them), JDBC client/token stores, `TokenEnhancer`s, signing keys built by your own `KeyPair` code
* OpenJPA: a custom `DBDictionary` (port what it changes to a Hibernate `Dialect` or `StatementInspector`), the
  `InverseManager` (Hibernate does not keep both sides of a relation in sync), sorting through a `TreeSet` with a comparator,
  a reference to an entity without `@ManyToOne` (OpenJPA stored a serialized copy only it can read), the generators `uuid-string` and
  `uuid-type4-string`,
  paged repository methods that can find the same entity several times, exceptions of `em.*` calls that are caught inside the
  transaction (Hibernate marks it rollback-only, OpenJPA did not), `@Transactional(timeout = ..)` (never took effect with OpenJPA,
  Hibernate aborts), `in` with an empty list in derived and criteria queries (OpenJPA: all rows, Hibernate: none), `merge()` of a row that was deleted meanwhile
  (OpenJPA: `OptimisticLockException`, Hibernate can insert it again), a `byte[]` changed in place (Hibernate writes it, OpenJPA did not
  notice), the state of entities after a rollback (OpenJPA restored the old values), `null` elements in an `@ElementCollection` (Hibernate
  does not store them), attributes mapped on getters where a fix needs the field, early
  persists the analysis cannot move safely (reported with the reason)
* code you cannot change: internal or third-party jars without a Jakarta version (detected after the last stage) and
  shared company libraries - the tool picks the version built for each Boot line (see above), it does not edit their code
* Boot 4: Undertow settings without a Tomcat counterpart (e.g. `max-http-post-size`) and code using the Undertow API
* Hibernate 6.6: code that creates an entity with a generated id, sets the id and saves/merges it (reported with
  file:line) - `merge()` now throws `OptimisticLockException` when no row has that id, where 5.6 inserted a new row; only
  the code knows whether it meant an update or an insert
* DB2 with `BOOLEAN` columns: attributes whose table is in your DDL scripts are mapped by it; for the others (reported)
  only the database knows whether the column is still `SMALLINT` - set `preferred_boolean_jdbc_type=SMALLINT` or map those attributes with `@JdbcTypeCode(SqlTypes.SMALLINT)`
* behaviour only tests can show: ID sequences and schema mapping against your real database; lazy loading; references
  to rows that do not exist (no foreign keys); the end-of-report checklist

## Verified
`tests/e2e.sh` (Maven, JDK 21) migrates six Boot 2.7 sample projects to **Boot 4.1.3**. Each has tests that are
green on the original code and must stay green after every stage, and the script checks that every commit came from
the tool (no manual fixes):
* `examples/legacy-demo`: JPA, Security, MVC, validation, JUnit 4, `spring.factories`, Actuator httptrace, Docker/CI
* `examples/legacy-openjpa`: runs on real OpenJPA 3.2.2 (enhancer, `persistence.xml`, OpenJPA API and annotations,
  `@Externalizer`, `@ReadOnly`, positional parameters) -> Hibernate 5.6 -> 6 -> 7
* `examples/legacy-cloud`: Springfox, Hystrix (fallback test), Ribbon settings, Sleuth, legacy OAuth2 resource server
  (401 tests), HttpClient 4, trailing-slash tests (including security on `/path/`), stale Mockito pin, Jenkinsfile,
  `openjdk` images, Maven wrapper 3.6.0
* `examples/legacy-authserver`: `@EnableAuthorizationServer` with HMAC-signed JWTs; a token is fetched from
  `/oauth/token` before and after migration
* `examples/legacy-multimodule`: root POM with `<dependencyManagement>`, a JPA library module, a web app using it
  and a worker app with Hystrix (version managed in the root); tests cross module boundaries
* `examples/legacy-company`: company parent (`acme-parent` 1.4.0 on Boot 2.7) and an internal javax /
  `spring.factories` starter, served from a fake Artifactory (`tests/build-company-repo.sh` builds a file-based Maven
  repo plus `settings.xml`); the test checks the starter's filter is still auto-configured after every stage. Its
  `acme-persistence` 1.0.0 is built on OpenJPA: the run adds the OpenJPA stage, switches it to the Hibernate 5 build
  there, then to the Hibernate 6/7 builds

`tests/test_codemods.py` and `tests/test_web.py` (`python3 -m unittest discover -s tests`) unit-test the codemods the samples do not exercise
(Zuul, Ribbon rules and settings, Hystrix commands, opaque/HMAC/SSO OAuth2, `OAuth2RestTemplate`, PEM signing keys,
Undertow, YAML editing, ID pinning modes, dialects, CI images, wrappers, ...). The generated code (authorization server
keys, `OAuth2RestTemplate` replacement, LoadBalancer configuration, Resilience4j commands) was also compiled and run
against the real Spring Security, Spring Cloud and Resilience4j jars. The settings that keep the Hibernate 5 format of
existing rows were checked on Hibernate 6.6 and 7.4 against 5.6 (DB2's column types and Hibernate's UTC binding
emulated on H2): same raw values in the columns, `ddl-auto=validate` passes, `= true` matches a `SMALLINT` 1; and a
full `migrate` of a Boot 2.7 project whose test pins the stored values stays green up to 4.1.
The dispatch rule was checked the same way over real HTTP: Boot 2.7 answers anonymous errors of `permitAll`
endpoints with 400/404/500, Boot 3.5 and 4.1 with an empty 401 - and with the rule again like 2.7; an SPA-style
client (GET for the `XSRF-TOKEN` cookie, POST it back) gets 200 on 2.7, no cookie and a rejected POST on 3.5/4.1,
and 200 again with the generated CSRF handler; a login made in a controller or in a custom login filter keeps the user
logged in on 2.7, is lost with the next request on 3.5/4.1 (401), and is kept again with the setting the tool adds.
A build on the Boot BOM without the starter parent: an unnamed `@RequestParam` and injection by parameter name work on
2.7, fail on 3.5/4.1 (500, `NoUniqueBeanDefinitionException`) and work again after the tool's POM change, also in a
multi-module build with a module outside the top POM's inheritance.
JSON of the same DTOs (hand-written acronym and lower-case accessors, Lombok `@Data`, `Date`, `Calendar`, `Locale`,
null for primitives, trailing content) over HTTP: Boot 4.1 differs from 3.5 in names, order, formats and accepted input;
after the tool's changes every response and every accepted or rejected request is identical to 3.5.
Native queries and JPQL on the same table with OpenJPA 3.2 and Hibernate 5.6, 6.6 and 7.4: casts of `SMALLINT`,
`INTEGER`, `BIGINT` and `CHAR(1)` values that work on OpenJPA fail on all three Hibernate versions and give OpenJPA's
values after the tool's rewrite; Hibernate 7.4 returns `Timestamp`/`Date`/`Time` again with the setting.
`select distinct ... order by` an unselected value (one and more sort keys, `desc`, aliases, several selected values,
subqueries): rejected by the database on all three Hibernate versions, OpenJPA's rows in OpenJPA's order after the
rewrite. Entities over HTTP (lazy to-one and collections, `@Transient` getters, null checks of lazy associations in a
controller, an entity changed after its transaction): Hibernate answers with HTTP 500, `[]` for `null`, loaded values and
silent writes; after the tool's changes every answer is OpenJPA's - `examples/legacy-openjpa` checks both over HTTP in
every stage. Parameters of another type (`Date`/`Timestamp`/`Calendar`/`Time` for `java.time` attributes, whole numbers
of another width) through `setParameter`, `@Query` and derived repository methods: OpenJPA answers all of them, Hibernate
5.6/6.6/7.4 reject them, after the tool's changes every call returns OpenJPA's rows. `avg()` of `Integer`/`Short`/`Long`
attributes in untyped and typed queries, `Object[]` rows, constructor expressions (`Integer`, `int`, `Number`, `Object`
parameters), aliases, subqueries, `having` and `order by`, and through repository methods returning `Integer`, `int`,
`Long`, `Double`, `Object`, `Optional<Integer>`, `List<Integer>`, `List<Object[]>`: OpenJPA's result types on all three
Hibernate versions after the rewrite; the sample checks both over HTTP in every stage. Fetch joins (inner and left, counts over fetch joins,
fetch joins whose owner is not selected, `Page` methods with and without `countQuery`, paging) and bulk updates/deletes
through a to-one path, on OpenJPA 3.2 and Hibernate 5.6, 6.6 and 7.4: every query runs on all three after the tool's
changes and returns each parent once with OpenJPA's counts; OpenJPA's own paging over a collection fetch join (it pages
the joined rows: page 2 of 2 returned the parent of page 1 again, total 4 for 3 parents) is not replicated. On
Hibernate 7.4.15 a paged collection fetch returned every row after the same query had run once without paging (query
plan cache); paged fetch-join queries get `hibernate.query.plan.cacheable=false` on Boot 4, which returns the page.
Long runs: on a generated project with 6,800 Java files and 32 Boot applications the tool's own steps (OpenJPA
conversion, post-fixes of the 3.5 and 4.1 stages) take about 2 minutes instead of 7 before 2.7.6 (same edits, file by
file); a method that saves 400 entities one after another (test-data seeding) took 13 minutes per pass of the
early-persist check before 2.7.9, and a migration runs that check 12 times per file (hours); now the whole fix takes
under 3 s even for 2,400 entities that each refer to the one before; a Java file declaring 400 entity classes made
each step take about 2 minutes before 2.7.11 (the entity model read the file once per class), now 8-14 s; all fixes
ran on thousands of damaged Java files (cut off, quotes, brackets and comment markers removed or added,
long runs of repeated tokens) without hanging; a JVM that waits forever is stopped with its thread dump, one that
computes without output is not.

Not verified: the Gradle path (implemented, untested; dependency detection is Maven-only), Gradle multi-project builds, Kotlin projects, non-H2 databases, PowerMock
(cannot run on JDK 21 at all, so no green baseline was possible here; the OpenRewrite recipe handles it).
Review the diff and run your integration tests against your real database before going live.
