"""Unit tests for the codemods/fixers that do not need a build (python3 -m unittest discover tests)."""
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import spring_migrate as sm  # noqa: E402

sm.OFFLINE = True
sm.STRICT_FIXERS = True       # a fix's exception fails the test instead of becoming a TODO in the report


class Project:
    def __init__(self, files: dict):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for name, text in files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")

    def __getitem__(self, name):
        return (self.root / name).read_text(encoding="utf-8")

    def exists(self, name):
        return (self.root / name).exists()

    def close(self):
        self.tmp.cleanup()


POM = """
<project>
  <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>2.7.13</version></parent>
  <properties>
    <java.version>11</java.version>
    <mockito.version>4.11.0</mockito.version>
  </properties>
  <dependencies>
    <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId></dependency>
    DEPS
  </dependencies>
</project>
"""


def pom(deps=""):
    return POM.replace("DEPS", deps)


class ConfigFileTest(unittest.TestCase):
    def test_yaml_flatten_remove_put(self):
        pr = Project({"src/main/resources/application.yml": """
            spring:
              application:
                name: demo
            zuul:
              routes:
                inv:
                  path: /inv/**
            list:
            - a
            - b
            ---
            spring.config.activate.on-profile: dev
            """})
        c = sm.ConfigFile(pr.root / "src/main/resources/application.yml")
        keys = {e["key"]: e["value"] for e in c.entries()}
        self.assertEqual(keys["zuul.routes.inv.path"], "/inv/**")
        self.assertEqual(keys["list[1]"], "b")
        c.remove("zuul.routes.inv.path")
        c.put("x.y", "/a/**")
        c.save()
        text = pr["src/main/resources/application.yml"]
        self.assertNotIn("zuul", text)
        self.assertIn("list:\n- a", text)
        self.assertIn("x.y: /a/**\n---", text)
        pr.close()


class NetflixTest(unittest.TestCase):
    def test_zuul_routes_to_gateway_mvc(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-zuul</artifactId></dependency>"),
            "src/main/resources/application.properties": """
                zuul.routes.inventory.path=/inventory/**
                zuul.routes.inventory.url=http://inv:8080
                zuul.routes.users.path=/api/users/**
                zuul.routes.users.serviceId=user-service
                zuul.routes.users.stripPrefix=false
                zuul.sensitive-headers=Cookie
                """,
            "src/main/java/a/App.java": """
                package a;
                import org.springframework.cloud.netflix.zuul.EnableZuulProxy;
                @EnableZuulProxy
                public class App {}
                """})
        changes, todo = sm.cm_zuul(pr.root)
        props = pr["src/main/resources/application.properties"]
        base = "spring.cloud.gateway.server.webmvc.routes"
        self.assertIn(f"{base}[0].uri=http://inv:8080", props)
        self.assertIn(f"{base}[0].predicates[0]=Path=/inventory/**", props)
        self.assertIn(f"{base}[0].filters[0]=StripPrefix=1", props)
        self.assertIn(f"{base}[0].filters[1]=RemoveRequestHeader=Cookie", props)
        self.assertIn(f"{base}[1].uri=lb://user-service", props)
        self.assertNotIn(f"{base}[1].filters[0]=StripPrefix", props)
        self.assertNotIn("zuul.", props)
        self.assertIn("spring-cloud-starter-gateway-server-webmvc", pr["pom.xml"])
        self.assertIn("spring-cloud-starter-loadbalancer", pr["pom.xml"])
        self.assertNotIn("EnableZuulProxy", pr["src/main/java/a/App.java"])
        pr.close()

    def test_ribbon_rule_and_servers(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-ribbon</artifactId></dependency>"),
            "src/main/resources/application.properties": "stores.ribbon.listOfServers=a:1, https://b:2\nribbon.eureka.enabled=false\n",
            "src/main/java/a/LbConfig.java": """
                package a;
                import com.netflix.loadbalancer.IRule;
                import com.netflix.loadbalancer.RandomRule;
                import org.springframework.cloud.netflix.ribbon.RibbonClient;
                import org.springframework.context.annotation.Bean;
                @RibbonClient(name = "stores", configuration = LbConfig.class)
                public class LbConfig {
                    @Bean
                    public IRule ribbonRule() { return new RandomRule(); }
                }
                """})
        sm.cm_ribbon(pr.root)
        j = pr["src/main/java/a/LbConfig.java"]
        self.assertIn("@LoadBalancerClient(name = \"stores\"", j)
        self.assertIn("new RandomLoadBalancer(", j)
        self.assertNotIn("com.netflix", j)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("spring.cloud.discovery.client.simple.instances.stores[0].uri=http://a:1", props)
        self.assertIn("spring.cloud.discovery.client.simple.instances.stores[1].uri=https://b:2", props)
        self.assertNotIn("ribbon", props)
        self.assertIn("spring-cloud-starter-loadbalancer", pr["pom.xml"])
        pr.close()

    def test_ribbon_settings_mapped(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-ribbon</artifactId></dependency>"
                           "<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-openfeign</artifactId></dependency>"),
            "src/main/java/a/App.java": "package a;\n@SpringBootApplication\npublic class App {}\n",
            "src/main/resources/application.properties": "\n".join([
                "stores.ribbon.MaxAutoRetries=1", "stores.ribbon.MaxAutoRetriesNextServer=2", "stores.ribbon.OkToRetryOnAllOperations=true",
                "stores.ribbon.ReadTimeout=5000", "ribbon.ServerListRefreshInterval=15000",
                "users.ribbon.NFLoadBalancerRuleClassName=com.netflix.loadbalancer.RandomRule",
                "billing.ribbon.NFLoadBalancerRuleClassName=com.acme.lb.MyRule",
                "ribbon.eager-load.enabled=true", "ribbon.eager-load.clients=stores,users",
                "secure.ribbon.IsSecure=true", "secure.ribbon.listOfServers=h:443", "ribbon.PoolMaxThreadsPerHost=10", ""])})
        changes, todo = sm.cm_ribbon(pr.root)
        props = pr["src/main/resources/application.properties"]
        lb = "spring.cloud.loadbalancer"
        self.assertIn(f"{lb}.clients.stores.retry.max-retries-on-same-service-instance=1", props)
        self.assertIn(f"{lb}.clients.stores.retry.max-retries-on-next-service-instance=2", props)
        self.assertIn(f"{lb}.clients.stores.retry.retry-on-all-operations=true", props)
        self.assertIn("spring.cloud.openfeign.client.config.stores.read-timeout=5000", props)
        self.assertIn(f"{lb}.cache.ttl=15000ms", props)
        self.assertIn(f"{lb}.eager-load.clients=stores,users", props)
        self.assertIn("spring.cloud.discovery.client.simple.instances.secure[0].uri=https://h:443", props)
        self.assertNotIn("ribbon", props.replace("spring-migrate", ""))
        gen = pr["src/main/java/a/LoadBalancerRulesConfiguration.java"]
        self.assertIn('@LoadBalancerClient(name = "users", configuration = RandomLoadBalancerConfiguration.class)', gen)
        self.assertIn("return new RandomLoadBalancer(", gen)
        self.assertIn("\nclass RandomLoadBalancerConfiguration {", gen)  # top level, not a member class: not picked up as configuration
        self.assertEqual([x for x in todo if "ribbon" in x.lower()], [x for x in todo if "com.acme.lb.MyRule" in x])
        self.assertTrue([x for x in todo if "com.acme.lb.MyRule" in x])
        self.assertTrue([x for x in changes if "ribbon.PoolMaxThreadsPerHost" in x])
        pr.close()

    def test_zuul_settings_mapped(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-zuul</artifactId></dependency>"),
            "src/main/resources/application.properties": "zuul.routes.inv.url=http://inv\nzuul.host.connect-timeout-millis=2000\n"
                                                         "zuul.host.socket-timeout-millis=10000\nzuul.add-host-header=true\n"
                                                         "zuul.ignored-services=*\nzuul.ignored-patterns=/inv/admin/**\n"})
        changes, todo = sm.cm_zuul(pr.root)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("spring.cloud.gateway.server.webmvc.http-client.connect-timeout=2000ms", props)
        self.assertIn("spring.cloud.gateway.server.webmvc.http-client.read-timeout=10000ms", props)
        self.assertIn("filters[4]=PreserveHostHeader", props)
        self.assertEqual(len([x for x in todo if "zuul." in x]), 1, todo)  # only ignored-patterns
        self.assertTrue([x for x in changes if "zuul.ignoredservices" in x])
        pr.close()

    def test_hystrix_fallback_gets_throwable_and_props(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-hystrix</artifactId></dependency>"),
            "src/main/java/a/Svc.java": """
                package a;
                import com.netflix.hystrix.contrib.javanica.annotation.HystrixCommand;
                import com.netflix.hystrix.contrib.javanica.annotation.HystrixProperty;
                public class Svc {
                    @HystrixCommand(commandKey = "price", fallbackMethod = "fb", ignoreExceptions = IllegalArgumentException.class,
                        commandProperties = {@HystrixProperty(name = "circuitBreaker.sleepWindowInMilliseconds", value = "5000")})
                    public String price(String sku, int qty) { return "x"; }
                    public String fb(String sku, int qty) { return "y"; }
                }
                """})
        sm.cm_hystrix(pr.root)
        j = pr["src/main/java/a/Svc.java"]
        self.assertIn('@CircuitBreaker(name = "price", fallbackMethod = "fb")', j)
        self.assertIn("public String fb(String sku, int qty, Throwable throwable)", j)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("resilience4j.circuitbreaker.instances.price.wait-duration-in-open-state=5000ms", props)
        self.assertIn("resilience4j.circuitbreaker.instances.price.ignore-exceptions[0]=java.lang.IllegalArgumentException", props)
        p = pr["pom.xml"]
        self.assertIn("spring-cloud-starter-circuitbreaker-resilience4j", p)
        self.assertIn("spring-cloud-dependencies", p)  # BOM added because none was present
        pr.close()

    def test_hystrix_command_subclass_and_request_context(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-hystrix</artifactId></dependency>"),
            "src/main/java/a/GetUser.java": """
                package a;
                import com.netflix.hystrix.HystrixCommand;
                import com.netflix.hystrix.HystrixCommandGroupKey;
                import com.netflix.hystrix.HystrixCommandKey;
                import com.netflix.hystrix.HystrixCommandProperties;
                public class GetUser extends HystrixCommand<String> {
                    private final String id;
                    public GetUser(String id) {
                        super(Setter.withGroupKey(HystrixCommandGroupKey.Factory.asKey("users"))
                                .andCommandKey(HystrixCommandKey.Factory.asKey("user"))
                                .andCommandPropertiesDefaults(HystrixCommandProperties.Setter()
                                        .withCircuitBreakerSleepWindowInMilliseconds(3000)
                                        .withExecutionTimeoutInMilliseconds(500)));
                        this.id = id;
                    }
                    @Override
                    protected String run() throws Exception {
                        return "user " + id;
                    }
                    @Override
                    protected String getFallback() {
                        return "unknown";
                    }
                }
                """,
            "src/main/java/a/Svc.java": """
                package a;
                import java.util.concurrent.Future;
                public class Svc {
                    String one() { return new GetUser("1").execute(); }
                    Future<String> two() { return new GetUser("2").queue(); }
                }
                """,
            "src/main/java/a/ContextFilter.java": """
                package a;
                import com.netflix.hystrix.strategy.concurrency.HystrixRequestContext;
                import java.io.IOException;
                import javax.servlet.*;
                public class ContextFilter implements Filter {
                    @Override
                    public void doFilter(ServletRequest req, ServletResponse res, FilterChain chain) throws IOException, ServletException {
                        HystrixRequestContext context = HystrixRequestContext.initializeContext();
                        try {
                            chain.doFilter(req, res);
                        } finally {
                            context.shutdown();
                        }
                    }
                }
                """})
        changes, todo = sm.cm_hystrix(pr.root)
        j = pr["src/main/java/a/GetUser.java"]
        self.assertIn("public class GetUser {", j)
        self.assertNotIn("com.netflix", j)
        self.assertNotIn("super(", j)
        self.assertNotIn("@Override", j)
        self.assertIn('CircuitBreaker.of("user", CircuitBreakerConfig.custom()', j)
        self.assertIn(".waitDurationInOpenState(Duration.ofSeconds(3))", j)
        self.assertIn(".minimumNumberOfCalls(20).failureRateThreshold(50)", j)
        self.assertIn("return CIRCUIT_BREAKER.executeCallable(this::run);", j)
        self.assertIn("return getFallback();", j)
        self.assertIn("public Future<String> queue() {", j)
        self.assertIn("this.id = id;", j)
        self.assertTrue([x for x in todo if "withExecutionTimeoutInMilliseconds(500)" in x], todo)
        f = pr["src/main/java/a/ContextFilter.java"]
        self.assertNotIn("Hystrix", f)
        self.assertNotIn("finally", f)
        self.assertIn("\n        chain.doFilter(req, res);\n    }", f)
        self.assertFalse([x for x in todo if "still references Hystrix" in x], todo)
        self.assertIn("spring-cloud-starter-circuitbreaker-resilience4j", pr["pom.xml"])
        pr.close()

    def test_hystrix_abstract_base_command(self):
        pr = Project({
            "pom.xml": pom("<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-hystrix</artifactId></dependency>"),
            "src/main/java/a/BaseCommand.java": """
                package a;
                import com.netflix.hystrix.HystrixCommand;
                import com.netflix.hystrix.HystrixCommandGroupKey;
                public abstract class BaseCommand<T> extends HystrixCommand<T> {
                    private static final Setter SETTER = Setter.withGroupKey(HystrixCommandGroupKey.Factory.asKey("base"));
                    protected BaseCommand() {
                        super(SETTER);
                    }
                }
                """,
            "src/main/java/a/Ping.java": """
                package a;
                public class Ping extends BaseCommand<String> {
                    @Override
                    protected String run() {
                        return "pong";
                    }
                }
                """})
        changes, todo = sm.cm_hystrix(pr.root)
        b = pr["src/main/java/a/BaseCommand.java"]
        self.assertIn("public abstract class BaseCommand<T> {", b)
        self.assertNotIn("SETTER", b)
        self.assertIn("CircuitBreakerRegistry.of(CircuitBreakerConfig.custom()", b)
        self.assertIn("CIRCUIT_BREAKERS.circuitBreaker(getClass().getSimpleName()).executeCallable(this::run)", b)
        self.assertIn("protected abstract T run() throws Exception;", b)
        self.assertIn("throw new UnsupportedOperationException(\"No fallback available.\");", b)
        self.assertNotIn("queue()", b)
        self.assertIn("@Override", pr["src/main/java/a/Ping.java"])  # still overrides BaseCommand.run()
        pr.close()


class OAuth2Test(unittest.TestCase):
    RS = """
        package a;
        import org.springframework.context.annotation.Configuration;
        import org.springframework.security.config.annotation.web.builders.HttpSecurity;
        import org.springframework.security.oauth2.config.annotation.web.configuration.EnableResourceServer;
        import org.springframework.security.oauth2.config.annotation.web.configuration.ResourceServerConfigurerAdapter;
        @Configuration
        @EnableResourceServer
        public class Rs extends ResourceServerConfigurerAdapter {
            @Override
            public void configure(HttpSecurity web) throws Exception {
                web.authorizeRequests().antMatchers("/admin/**").access("#oauth2.hasScope('admin')").anyRequest().authenticated();
            }
        }
        """
    DEP = "<dependency><groupId>org.springframework.security.oauth.boot</groupId><artifactId>spring-security-oauth2-autoconfigure</artifactId><version>2.6.8</version></dependency>"

    def test_opaque_token_info(self):
        pr = Project({"pom.xml": pom(self.DEP), "src/main/java/a/Rs.java": self.RS,
                      "src/main/resources/application.properties":
                          "security.oauth2.resource.token-info-uri=http://auth/oauth/check_token\n"
                          "security.oauth2.client.client-id=rs\nsecurity.oauth2.client.client-secret=s\n"})
        sm.cm_legacy_oauth2(pr.root)
        j = pr["src/main/java/a/Rs.java"]
        self.assertIn("oauth2.opaqueToken(Customizer.withDefaults())", j)
        self.assertIn("hasAuthority('SCOPE_admin')", j)
        self.assertIn("http.authorizeRequests()", j)  # parameter renamed to http
        props = pr["src/main/resources/application.properties"]
        self.assertIn("spring.security.oauth2.resourceserver.opaquetoken.introspection-uri=http://auth/oauth/check_token", props)
        self.assertIn("spring.security.oauth2.resourceserver.opaquetoken.client-id=rs", props)
        self.assertIn("spring-boot-starter-oauth2-resource-server", pr["pom.xml"])
        self.assertNotIn("autoconfigure", pr["pom.xml"])
        pr.close()

    def test_hmac_key(self):
        pr = Project({"pom.xml": pom(self.DEP), "src/main/java/a/Rs.java": self.RS,
                      "src/main/resources/application.yml": "security:\n  oauth2:\n    resource:\n      jwt:\n        key-value: s3cr3t\n"})
        sm.cm_legacy_oauth2(pr.root)
        j = pr["src/main/java/a/Rs.java"]
        self.assertIn("NimbusJwtDecoder.withSecretKey", j)
        self.assertIn("app.legacy-oauth2.jwt.hmac-secret: s3cr3t", pr["src/main/resources/application.yml"])
        pr.close()

    def test_sso_client(self):
        pr = Project({"pom.xml": pom(self.DEP),
                      "src/main/java/a/Web.java": """
                          package a;
                          import org.springframework.boot.autoconfigure.security.oauth2.client.EnableOAuth2Sso;
                          import org.springframework.security.config.annotation.web.builders.HttpSecurity;
                          @EnableOAuth2Sso
                          public class Web extends org.springframework.security.config.annotation.web.configuration.WebSecurityConfigurerAdapter {
                              protected void configure(HttpSecurity http) throws Exception { http.authorizeRequests().anyRequest().authenticated(); }
                          }
                          """,
                      "src/main/resources/application.properties":
                          "security.oauth2.client.client-id=web\nsecurity.oauth2.client.client-secret=s\n"
                          "security.oauth2.client.access-token-uri=http://auth/oauth/token\n"
                          "security.oauth2.client.user-authorization-uri=http://auth/oauth/authorize\n"
                          "security.oauth2.resource.user-info-uri=http://auth/me\n"})
        sm.cm_legacy_oauth2(pr.root)
        j = pr["src/main/java/a/Web.java"]
        self.assertIn("http.oauth2Login(Customizer.withDefaults());", j)
        self.assertNotIn("EnableOAuth2Sso", j)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("spring.security.oauth2.client.registration.legacy.client-id=web", props)
        self.assertIn("spring.security.oauth2.client.provider.legacy.token-uri=http://auth/oauth/token", props)
        self.assertIn("spring.security.oauth2.client.registration.legacy.authorization-grant-type=authorization_code", props)
        self.assertIn("spring-boot-starter-oauth2-client", pr["pom.xml"])
        pr.close()


    AS = """
        package a;
        import org.springframework.beans.factory.annotation.Value;
        import org.springframework.context.annotation.Bean;
        import org.springframework.context.annotation.Configuration;
        import org.springframework.security.oauth2.config.annotation.configurers.ClientDetailsServiceConfigurer;
        import org.springframework.security.oauth2.config.annotation.web.configuration.AuthorizationServerConfigurerAdapter;
        import org.springframework.security.oauth2.config.annotation.web.configuration.EnableAuthorizationServer;
        import org.springframework.security.oauth2.provider.token.store.JwtAccessTokenConverter;
        @Configuration
        @EnableAuthorizationServer
        public class Auth extends AuthorizationServerConfigurerAdapter {
            @Value("${jwt.signing-key}") private String signingKey;
            @Override
            public void configure(ClientDetailsServiceConfigurer clients) throws Exception {
                clients.inMemory().withClient("svc").secret("{noop}s").authorizedGrantTypes("client_credentials").scopes("read");
            }
            @Bean
            public JwtAccessTokenConverter accessTokenConverter() {
                JwtAccessTokenConverter converter = new JwtAccessTokenConverter();
                converter.setSigningKey(signingKey);
                return converter;
            }
        }
        """

    def _auth_server(self, props):
        pr = Project({"pom.xml": pom(self.DEP), "src/main/java/a/Auth.java": self.AS,
                      "src/main/resources/application.properties": props})
        changes, todo = sm.cm_authorization_server(pr.root)
        return pr, pr["src/main/java/a/Auth.java"], changes, todo

    def test_auth_server_pem_key_from_config(self):
        pr, j, changes, todo = self._auth_server("jwt.signing-key=-----BEGIN RSA PRIVATE KEY-----\\nMIIE\\n-----END RSA PRIVATE KEY-----\n")
        self.assertIn("KeyPair keyPair = pemKeyPair((signingKey).trim());", j)
        self.assertIn("static KeyPair pemKeyPair(String pem)", j)
        self.assertIn(".keyID(UUID.nameUUIDFromBytes(keyPair.getPublic().getEncoded()).toString())", j)  # same kid on every instance
        self.assertNotIn("KeyPairGenerator", j)
        self.assertFalse([x for x in todo if "signing key" in x.lower() or "PEM" in x], todo)
        pr.close()

    def test_auth_server_key_set_per_environment(self):
        pr, j, changes, todo = self._auth_server("jwt.signing-key=${JWT_KEY}\n")
        self.assertIn('if (legacyKey.startsWith("-----BEGIN")) {', j)
        self.assertIn("context.getJwsHeader().algorithm(MacAlgorithm.HS256);", j)
        self.assertIn("import com.nimbusds.jose.jwk.JWK;", j)
        pr.close()

    def test_auth_server_hmac_key_trimmed(self):
        pr, j, changes, todo = self._auth_server("jwt.signing-key=s3cr3t\n")
        self.assertIn("byte[] secret = (signingKey).trim().getBytes(StandardCharsets.UTF_8);", j)
        self.assertNotIn("pemKeyPair", j)
        pr.close()


    RT_CONFIG = """
        package a;
        import org.springframework.boot.context.properties.ConfigurationProperties;
        import org.springframework.context.annotation.Bean;
        import org.springframework.context.annotation.Configuration;
        import org.springframework.security.oauth2.client.OAuth2RestTemplate;
        import org.springframework.security.oauth2.client.token.grant.client.ClientCredentialsResourceDetails;
        import org.springframework.security.oauth2.config.annotation.web.configuration.EnableOAuth2Client;
        import org.springframework.web.client.RestTemplate;
        @Configuration
        @EnableOAuth2Client
        public class Clients {
            @Bean
            @ConfigurationProperties(prefix = "backend.oauth2")
            public ClientCredentialsResourceDetails backendResourceDetails() {
                return new ClientCredentialsResourceDetails();
            }

            @Bean
            public OAuth2RestTemplate backendRestTemplate(ClientCredentialsResourceDetails backendResourceDetails) {
                OAuth2RestTemplate template = new OAuth2RestTemplate(backendResourceDetails);
                template.setErrorHandler(new Handler());
                return template;
            }

            @Bean
            public RestTemplate plainRestTemplate() {
                return new RestTemplate();
            }
        }
        """

    def test_oauth2_rest_template_client_credentials(self):
        pr = Project({"pom.xml": pom(self.DEP), "src/main/java/a/Clients.java": self.RT_CONFIG,
                      "src/main/java/a/Svc.java": "package a;\nimport lombok.RequiredArgsConstructor;\n"
                                                  "import org.springframework.security.oauth2.client.OAuth2RestTemplate;\n"
                                                  "@RequiredArgsConstructor\npublic class Svc {\n"
                                                  "    private final OAuth2RestTemplate backend;\n"
                                                  "    String get() { return backend.getForObject(\"/x\", String.class); }\n}\n",
                      "src/main/resources/application.yml": "backend:\n  oauth2:\n    clientId: svc\n    client-secret: s\n"
                                                            "    access-token-uri: http://auth/oauth/token\n    scope: read,write\n",
                      "src/main/resources/application-prod.yml": "backend:\n  oauth2:\n    client-secret: prod\n"})
        changes, todo = sm.cm_legacy_oauth2(pr.root)
        c = pr["src/main/java/a/Clients.java"]
        self.assertIn("public RestTemplate backendRestTemplate(ClientRegistrationRepository clientRegistrations, "
                      "OAuth2AuthorizedClientService authorizedClients) {", c)
        self.assertIn("RestTemplate template = new RestTemplate();\n        template.setErrorHandler(new Handler());", c)
        self.assertIn("new AuthorizedClientServiceOAuth2AuthorizedClientManager(clientRegistrations, authorizedClients));", c)
        self.assertIn('oauth2.setClientRegistrationIdResolver(request -> "backend");', c)
        self.assertIn("template.getInterceptors().add(oauth2);\n        return template;", c)
        self.assertNotIn("ResourceDetails", c)  # the details bean only fed the template
        self.assertNotIn("EnableOAuth2Client", c)
        self.assertNotIn("import org.springframework.security.oauth2.client.RestTemplate", c)
        self.assertNotIn("ConfigurationProperties", c)
        self.assertIn("import org.springframework.security.oauth2.client.web.client.OAuth2ClientHttpRequestInterceptor;", c)
        y = pr["src/main/resources/application.yml"]
        self.assertIn("spring.security.oauth2.client.registration.backend.client-id: ${backend.oauth2.clientId}", y)
        self.assertIn("spring.security.oauth2.client.registration.backend.client-secret: ${backend.oauth2.client-secret}", y)
        self.assertIn("spring.security.oauth2.client.provider.backend.token-uri: ${backend.oauth2.access-token-uri}", y)
        self.assertIn("spring.security.oauth2.client.registration.backend.authorization-grant-type: client_credentials", y)
        self.assertIn("spring.security.oauth2.client.registration.backend.scope: read,write", y)
        self.assertIn("client-secret: prod", pr["src/main/resources/application-prod.yml"])  # profile value still applies
        s = pr["src/main/java/a/Svc.java"]
        self.assertIn('@Qualifier("backendRestTemplate") RestTemplate backend;', s)  # a second RestTemplate bean exists
        self.assertIn("Qualifier", pr["lombok.config"])
        self.assertFalse([x for x in todo if "OAuth2RestTemplate" in x], todo)
        pr.close()

    def test_oauth2_rest_template_from_legacy_boot_properties(self):
        pr = Project({"pom.xml": pom(self.DEP),
                      "src/main/java/a/Cfg.java": """
                          package a;
                          import org.springframework.context.annotation.Bean;
                          import org.springframework.security.oauth2.client.OAuth2ClientContext;
                          import org.springframework.security.oauth2.client.OAuth2RestTemplate;
                          import org.springframework.security.oauth2.client.resource.OAuth2ProtectedResourceDetails;
                          public class Cfg {
                              @Bean
                              public OAuth2RestTemplate oauth2RestTemplate(OAuth2ProtectedResourceDetails details, OAuth2ClientContext context) {
                                  return new OAuth2RestTemplate(details, context);
                              }
                          }
                          """,
                      "src/main/resources/application.properties":
                          "security.oauth2.client.client-id=svc\nsecurity.oauth2.client.client-secret=s\n"
                          "security.oauth2.client.access-token-uri=http://auth/oauth/token\nsecurity.oauth2.client.grant-type=client_credentials\n"})
        changes, todo = sm.cm_legacy_oauth2(pr.root)
        c = pr["src/main/java/a/Cfg.java"]
        self.assertIn('oauth2.setClientRegistrationIdResolver(request -> "legacy");', c)
        self.assertNotIn("OAuth2ClientContext", c)
        self.assertNotIn("OAuth2ProtectedResourceDetails", c)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("spring.security.oauth2.client.registration.legacy.authorization-grant-type=client_credentials", props)
        self.assertFalse([x for x in todo if "OAuth2RestTemplate" in x or "legacy" in x], todo)
        pr.close()

    def test_oauth2_rest_template_all_or_nothing(self):
        cfg = self.RT_CONFIG.replace("return new ClientCredentialsResourceDetails();",
                                     "ClientCredentialsResourceDetails d = new ClientCredentialsResourceDetails();\n"
                                     "                d.setClientId(props.clientId());\n                return d;")
        pr = Project({"pom.xml": pom(self.DEP), "src/main/java/a/Clients.java": cfg})
        changes, todo = sm.cm_oauth2_rest_template(pr.root)
        self.assertEqual(changes, [])
        self.assertIn("new OAuth2RestTemplate(backendResourceDetails)", pr["src/main/java/a/Clients.java"])
        self.assertTrue([x for x in todo if "left unchanged everywhere" in x], todo)
        pr.close()

    def test_sso_without_own_configure(self):
        pr = Project({"pom.xml": pom(self.DEP),
                      "src/main/java/a/App.java": "package a;\nimport org.springframework.boot.autoconfigure.security.oauth2.client.EnableOAuth2Sso;\n"
                                                  "@EnableOAuth2Sso\npublic class App {}\n",
                      "src/main/java/a/Sec.java": "package a;\npublic class Sec {\n    @Bean\n"
                                                  "    public SecurityFilterChain chain(HttpSecurity http) throws Exception {\n"
                                                  "        return http.build();\n    }\n}\n"})
        changes, todo = sm.cm_legacy_oauth2(pr.root)
        self.assertIn("http.oauth2Login(Customizer.withDefaults());", pr["src/main/java/a/Sec.java"])
        self.assertNotIn("EnableOAuth2Sso", pr["src/main/java/a/App.java"])
        self.assertFalse([x for x in todo if "oauth2Login" in x], todo)
        pr.close()


class JpaTest(unittest.TestCase):
    def test_jpql_positional(self):
        pr = Project({"src/main/java/a/Repo.java": """
            package a;
            public interface Repo {
                @Query("select u from User u where u.name = ? and u.city = 'a?b' and u.age > ?")
                Object find(String n, int a);
                @Query(value = "select * from users where name = ?", nativeQuery = true)
                Object nat(String n);
            }
            """, "src/main/resources/META-INF/orm.xml": "<named-query name=\"q\"><query>select x from X x where x.a = ? or x.b = ?</query></named-query>"})
        sm.cm_jpql_positional(pr.root)
        j = pr["src/main/java/a/Repo.java"]
        self.assertIn("u.name = ?1 and u.city = 'a?b' and u.age > ?2", j)
        self.assertIn("where name = ?\"", j)  # native query untouched
        self.assertIn("x.a = ?1 or x.b = ?2", pr["src/main/resources/META-INF/orm.xml"])
        pr.close()

    def test_jpql_positional_leaves_spel_alone(self):
        spel = ("select h from H h where h.day = :#{#day == null ? null : #day.toLocalDate()} "
                "and h.n = ?#{[1]?.intValue()} and h.c = :c")
        pr = Project({"src/main/java/a/Repo.java": f"""
            package a;
            public interface Repo {{
                @Query("{spel}")
                Object find(@Param("day") java.sql.Date day, Integer n, @Param("c") String c);
                @Query("select h from H h where h.a = ?#{{[0]?.longValue()}} and h.b = ?")
                Object mixed(Integer a, String b);
            }}
            """})
        sm.cm_jpql_positional(pr.root)
        j = pr["src/main/java/a/Repo.java"]
        self.assertIn(spel, j)
        self.assertIn("h.a = ?#{[0]?.longValue()} and h.b = ?1", j)
        pr.close()

    ENTITY = """
        package a;
        import javax.persistence.*;
        @Entity
        public class E {
            @Id
            @GeneratedValue
            private Long id;
        }
        """

    def test_pin_sequence(self):
        pr = Project({"src/main/java/a/E.java": self.ENTITY})
        sm.cm_pin_generated_ids(pr.root)
        j = pr["src/main/java/a/E.java"]
        self.assertIn('@SequenceGenerator(name = "hibernate_sequence", sequenceName = "hibernate_sequence", allocationSize = 1)', j)
        self.assertIn("GenerationType.SEQUENCE", j)
        # idempotent
        self.assertEqual(sm.cm_pin_generated_ids(pr.root)[0], [])
        pr.close()

    def test_pin_identity_for_mysql_without_new_mappings(self):
        pr = Project({"src/main/java/a/E.java": self.ENTITY.replace("Long id", "long id"),
                      "src/main/resources/application.properties":
                          "spring.datasource.url=jdbc:mysql://db/x\nspring.jpa.properties.hibernate.id.new_generator_mappings=false\n"})
        sm.cm_pin_generated_ids(pr.root)
        self.assertIn("@GeneratedValue(strategy = GenerationType.IDENTITY)", pr["src/main/java/a/E.java"])
        pr.close()

    def test_uuid_ids_untouched(self):
        pr = Project({"src/main/java/a/E.java": self.ENTITY.replace("Long id", "java.util.UUID id")})
        self.assertEqual(sm.cm_pin_generated_ids(pr.root)[0], [])
        pr.close()

    def test_openjpa_relations(self):
        pr = Project({"src/main/java/a/O.java": """
            package a;
            import java.util.List;
            import javax.persistence.*;
            import org.apache.openjpa.persistence.ElementDependent;
            import org.apache.openjpa.persistence.jdbc.ForeignKey;
            @Entity
            public class O {
                @Id Long id;
                @OneToMany(mappedBy = "o")
                @ElementDependent
                private List<L> lines;
                @ManyToOne
                @ForeignKey(name = "FK_X")
                private O parent;
            }
            """})
        _, todo = sm.cm_openjpa_annotations(pr.root)
        j = pr["src/main/java/a/O.java"]
        self.assertIn('@OneToMany(mappedBy = "o", orphanRemoval = true)', j)
        self.assertNotIn("openjpa", j)
        self.assertTrue(any("ForeignKey" in t for t in todo))
        pr.close()

    def test_dialects(self):
        pr = Project({"src/main/resources/application.properties":
                      "spring.jpa.database-platform=org.hibernate.dialect.PostgreSQL95Dialect\n"
                      "spring.jpa.properties.hibernate.id.new_generator_mappings=true\nx=1\n"})
        sm.fix_hibernate_props(pr.root)
        self.assertEqual(pr["src/main/resources/application.properties"],
                         "spring.jpa.database-platform=org.hibernate.dialect.PostgreSQLDialect\nx=1\n")
        pr.close()


class FixersTest(unittest.TestCase):
    def test_stale_pins(self):
        pr = Project({"pom.xml": pom()})
        sm.cm_stale_version_pins(pr.root)
        self.assertNotIn("mockito.version", pr["pom.xml"])
        self.assertIn("<java.version>11</java.version>", pr["pom.xml"])
        pr.close()

    def test_images_and_ci(self):
        pr = Project({"Dockerfile": "FROM maven:3.8-openjdk-11 AS b\nFROM openjdk:11-jre-slim\nFROM postgres:11\n",
                      ".gitlab-ci.yml": "image: maven:3-jdk-11\n", ".travis.yml": "jdk: openjdk11\n"})
        sm.fix_containers_and_ci(pr.root, 21)
        self.assertEqual(pr["Dockerfile"], "FROM maven:3.9-eclipse-temurin-21 AS b\nFROM eclipse-temurin:21-jre\nFROM postgres:11\n")
        self.assertIn("maven:3.9-eclipse-temurin-21", pr[".gitlab-ci.yml"])
        self.assertIn("jdk: openjdk21", pr[".travis.yml"])
        pr.close()

    def test_httptrace(self):
        pr = Project({"src/main/resources/application.properties":
                      "management.endpoints.web.exposure.include=health,httptrace\nmanagement.trace.http.enabled=true\n",
                      "src/main/java/a/T.java": "import org.springframework.boot.actuate.trace.http.InMemoryHttpTraceRepository;\n"
                                                "class T { Object r = new InMemoryHttpTraceRepository(); }\n"})
        sm.fix_httptrace(pr.root)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("management.endpoints.web.exposure.include=health,httpexchanges", props)
        self.assertIn("management.httpexchanges.recording.enabled=true", props)
        self.assertIn("org.springframework.boot.actuate.web.exchanges.InMemoryHttpExchangeRepository", pr["src/main/java/a/T.java"])
        pr.close()

    def test_wrappers(self):
        pr = Project({".mvn/wrapper/maven-wrapper.properties": "distributionUrl=https://x/apache-maven-3.6.0-bin.zip\ndistributionSha256Sum=abc\n",
                      "gradle/wrapper/gradle-wrapper.properties": "distributionUrl=https\\://services.gradle.org/distributions/gradle-7.4-bin.zip\n"})
        sm.fix_build_wrappers(pr.root, "4.1")
        self.assertIn("apache-maven-3.9.11-bin", pr[".mvn/wrapper/maven-wrapper.properties"])
        self.assertNotIn("Sha256", pr[".mvn/wrapper/maven-wrapper.properties"])
        self.assertIn("gradle-8.14.3-bin", pr["gradle/wrapper/gradle-wrapper.properties"])
        pr.close()

    def test_trailing_slash_filter(self):
        pr = Project({"pom.xml": pom(), "src/main/java/a/App.java": "package a;\n@SpringBootApplication\npublic class App {}\n"})
        sm.fix_trailing_slash(pr.root)
        self.assertIn("UrlHandlerFilter.trailingSlashHandler", pr["src/main/java/a/TrailingSlashCompatibilityConfig.java"])
        self.assertEqual(sm.fix_trailing_slash(pr.root), [])
        pr.close()

    def test_boot_bump_and_cloud_train(self):
        pr = Project({"pom.xml": pom().replace("2.7.13", "4.0.10").replace("<java.version>", "<spring-cloud.version>2025.0.3</spring-cloud.version>\n    <java.version>")})
        sm.bump_boot(pr.root, "4.1.3")
        sm.fix_spring_cloud_train(pr.root, "4.1")
        self.assertIn("<version>4.1.3</version>", pr["pom.xml"])
        self.assertIn("<spring-cloud.version>2025.1.5</spring-cloud.version>", pr["pom.xml"])
        pr.close()

    def test_properties_migrator_parse(self):
        log = ("Property source 'Config resource 'class path resource [application.properties]'':\n"
               "\tKey: spring.redis.host\n\t\tLine: 3\n\t\tReplacement: spring.data.redis.host\n"
               "\tKey: server.max-http-header-size\n\t\tLine: 4\n\t\tReplacement: server.max-http-request-header-size\n"
               "The use of configuration keys that are no longer supported was found in the environment:\n"
               "\tKey: spring.foo\n\t\tLine: 5\n\t\tReason: none\n")
        renames, gone = sm.parse_properties_migrator(log)
        self.assertEqual(renames["spring.redis.host"], "spring.data.redis.host")
        self.assertEqual(gone, {"spring.foo": "none"})
        pr = Project({"src/main/resources/application.properties": "a=1\nspring.redis.host=r\n"})
        sm.apply_property_renames(pr.root, renames)
        self.assertEqual(pr["src/main/resources/application.properties"], "a=1\nspring.data.redis.host=r\n")
        pr.close()

    def test_httpclient5_parse_exception(self):
        pr = Project({"src/main/java/a/C.java": """
            package a;
            import org.apache.hc.core5.http.io.entity.EntityUtils;
            class C {
                String get(org.apache.hc.core5.http.HttpEntity e) throws java.io.IOException { return EntityUtils.toString(e); }
            }
            """})
        sm.fix_httpclient5_checked(pr.root)
        j = pr["src/main/java/a/C.java"]
        self.assertIn("return entityToString(e);", j)
        self.assertIn("catch (org.apache.hc.core5.http.ParseException e)", j)
        pr.close()


class JaxbBindingTest(unittest.TestCase):
    def test_xjc_namespace_stays_and_earlier_runs_are_repaired(self):
        xjb = ('<jaxb:bindings xmlns:jaxb="http://java.sun.com/xml/ns/jaxb" xmlns:xjc="http://java.sun.com/xml/ns/jaxb/xjc" '
               'jaxb:extensionBindingPrefixes="xjc" version="2.1">\n  <jaxb:globalBindings><xjc:javaType name="java.time.LocalDate" '
               'xmlType="xs:date" adapter="a.B"/></jaxb:globalBindings>\n</jaxb:bindings>\n')
        jaxws = '<jaxws:bindings xmlns:jaxws="http://java.sun.com/xml/ns/jaxws" wsdlLocation="UrvService.wsdl"/>\n'
        broken = xjb.replace("http://java.sun.com/xml/ns/jaxb/xjc", "https://jakarta.ee/xml/ns/jaxb/xjc")
        pr = Project({"src/main/resources/binding/datetime.xjb.xml": xjb, "src/main/resources/binding/jaxws.binding.xml": jaxws,
                      "src/main/resources/binding/old.xjb": broken})
        sm.fix_jaxb_tooling(pr.root)
        for name in ("datetime.xjb.xml", "old.xjb"):
            out = pr["src/main/resources/binding/" + name]
            self.assertIn('xmlns:jaxb="https://jakarta.ee/xml/ns/jaxb"', out)
            self.assertIn('xmlns:xjc="http://java.sun.com/xml/ns/jaxb/xjc"', out)   # XJC namespace did not move
            self.assertIn('version="3.0"', out)
        self.assertIn('xmlns:jaxws="https://jakarta.ee/xml/ns/jaxws"', pr["src/main/resources/binding/jaxws.binding.xml"])
        self.assertEqual(sm.fix_jaxb_tooling(pr.root)[0], [])                       # idempotent
        pr.close()


class JaxbVersionAndPluginDepsTest(unittest.TestCase):
    def test_versions_bumped_in_jaxws_files_and_inline_customizations(self):
        jaxws = ('<jaxws:bindings xmlns:jaxws="http://java.sun.com/xml/ns/jaxws" xmlns:jaxb="http://java.sun.com/xml/ns/jaxb" '
                 'version="2.1" wsdlLocation="S.wsdl"><jaxb:bindings node="//xs:schema"><jaxb:globalBindings/></jaxb:bindings></jaxws:bindings>\n')
        wsdl = ('<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" xmlns:jaxb="http://java.sun.com/xml/ns/jaxb" '
                'xmlns:xjc="http://java.sun.com/xml/ns/jaxb/xjc"><types><xs:schema jaxb:version="2.1" jaxb:extensionBindingPrefixes="xjc"/></types></definitions>\n')
        pr = Project({"src/main/resources/ws/jaxws.binding.xml": jaxws, "src/main/resources/ws/S.wsdl": wsdl})
        sm.fix_jaxb_tooling(pr.root)
        j, w = pr["src/main/resources/ws/jaxws.binding.xml"], pr["src/main/resources/ws/S.wsdl"]
        self.assertIn('version="3.0"', j)
        self.assertIn('xmlns:jaxws="https://jakarta.ee/xml/ns/jaxws"', j)
        self.assertIn('jaxb:version="3.0"', w)
        self.assertIn('xmlns:jaxb="https://jakarta.ee/xml/ns/jaxb"', w)
        self.assertIn('xmlns:xjc="http://java.sun.com/xml/ns/jaxb/xjc"', w)
        pr.close()

    def test_plugin_dependencies_are_planned(self):
        pr = Project({"pom.xml": """<project><groupId>at.acme</groupId><artifactId>app</artifactId>
  <build><plugins><plugin><groupId>org.codehaus.mojo</groupId><artifactId>exec-maven-plugin</artifactId>
    <dependencies><dependency><groupId>at.acme.spring</groupId><artifactId>commons-lang</artifactId><version>1.48.29</version></dependency></dependencies>
  </plugin></plugins></build></project>"""})
        refs = {(r.group, r.artifact, r.version) for r in sm.collect_dependency_refs(pr.root)}
        self.assertIn(("at.acme.spring", "commons-lang", "1.48.29"), refs)
        plan = {"dependencies": [{"coordinate": "at.acme.spring:commons-lang", "upgrades": {"3.5": "2.7.4"}}]}
        sm.apply_dependency_plan(pr.root, plan, "3.5")
        self.assertIn("<artifactId>commons-lang</artifactId><version>2.7.4</version>", pr["pom.xml"])
        pr.close()


class DowngradedBootManagedTest(unittest.TestCase):
    def test_older_explicit_versions_yield_to_boot(self):
        with tempfile.TemporaryDirectory() as t:
            local = Path(t) / "repo"
            bom = local / "org/springframework/boot/spring-boot-dependencies/3.5.16/spring-boot-dependencies-3.5.16.pom"
            bom.parent.mkdir(parents=True)
            bom.write_text("<project><properties><logback.version>1.5.34</logback.version><slf4j.version>2.0.18</slf4j.version></properties>"
                           "<dependencyManagement><dependencies>"
                           "<dependency><groupId>ch.qos.logback</groupId><artifactId>logback-classic</artifactId><version>${logback.version}</version></dependency>"
                           "<dependency><groupId>org.slf4j</groupId><artifactId>slf4j-api</artifactId><version>${slf4j.version}</version></dependency>"
                           "</dependencies></dependencyManagement></project>")
            pr = Project({"pom.xml": """<project><properties><old.slf4j>1.7.36</old.slf4j></properties>
  <dependencyManagement><dependencies>
    <dependency><groupId>org.slf4j</groupId><artifactId>slf4j-api</artifactId><version>${old.slf4j}</version></dependency>
  </dependencies></dependencyManagement>
  <dependencies>
    <dependency><groupId>ch.qos.logback</groupId><artifactId>logback-classic</artifactId><version>1.2.13</version></dependency>
    <dependency><groupId>ch.qos.logback</groupId><artifactId>logback-core</artifactId><version>1.2.13</version></dependency>
  </dependencies>
  <build><plugins><plugin><artifactId>exec-maven-plugin</artifactId><dependencies>
    <dependency><groupId>ch.qos.logback</groupId><artifactId>logback-classic</artifactId><version>1.2.13</version></dependency>
  </dependencies></plugin></plugins></build>
</project>"""})
            changes, todo = sm.fix_downgraded_boot_managed(pr.root, "3.5.16", local)
            pom = pr["pom.xml"]
            self.assertNotIn("slf4j-api", pom)                   # a managed entry without a version would hide the one of Boot's BOM
            self.assertIn("<artifactId>logback-classic</artifactId></dependency>", pom)             # dependency: Boot's version
            self.assertIn("<artifactId>logback-classic</artifactId><version>1.5.34</version>", pom) # plugin dependency: set
            self.assertIn("<artifactId>logback-core</artifactId><version>1.2.13</version>", pom)    # not managed here: untouched
            self.assertEqual(len(changes), 3)
            self.assertEqual(sm.fix_downgraded_boot_managed(pr.root, "3.5.16", local)[0], [])        # idempotent
            pr.close()


class CompileAutofixTest(unittest.TestCase):
    SRC = """package a;
class S {
    String f(Object o) {
        switch (o) {
            case CharSequence cs -> {
                return "cs";
            }
            case String s -> {
                return "s";
            }
            default -> {
                return "x";
            }
        }
    }
}
"""

    def test_dominated_arm_removed_german_javac(self):
        pr = Project({"src/main/java/a/S.java": self.SRC})
        f = pr.root / "src/main/java/a/S.java"
        log = pr.root / "build.log"
        log.write_text(f"[ERROR] {f}:[8,18] Dieses case-Label wird von einem vorherigen case-Label dominiert\n", encoding="utf-8")
        self.assertEqual(len(sm.autofix_compile_errors(pr.root, log)), 1)
        out = pr["src/main/java/a/S.java"]
        self.assertNotIn("case String s", out)
        self.assertIn("case CharSequence cs -> {\n                return \"cs\";\n            }\n            default -> {", out)
        pr.close()

    def test_hibernate6_types(self):
        pr = Project({"src/main/java/a/W.java": "import org.hibernate.query.internal.NativeQueryImpl;\n"
                                                "import org.hibernate.query.spi.NativeQueryImplementor;\nclass W {}\n"})
        sm.fix_hibernate6_types(pr.root)
        out = pr["src/main/java/a/W.java"]
        self.assertIn("import org.hibernate.query.sql.internal.NativeQueryImpl;", out)
        self.assertIn("import org.hibernate.query.sql.spi.NativeQueryImplementor;", out)
        pr.close()


class UpdateSupportTest(unittest.TestCase):
    def test_state_file_and_changelog(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            sm.write_state(root, target="4.1", java=21, boot_line="3.5", skip_frontend=None)
            st = sm.read_state(root)
            self.assertEqual((st["target"], st["java"], st["boot_line"], st["tool_version"]), ("4.1", 21, "3.5", sm.__version__))
            self.assertNotIn("skip_frontend", st)                       # None values are not recorded
            self.assertTrue(all(sm.vtuple(v) <= sm.vtuple(sm.__version__) for v, _ in sm.CHANGELOG))

    def test_querydsl_jpa_classifier_and_repair(self):
        pr = Project({"pom.xml": """<project><dependencies>
    <dependency><groupId>com.querydsl</groupId><artifactId>querydsl-apt</artifactId><version>4.4.0</version><classifier>jpa</classifier></dependency>
    <dependency><groupId>com.querydsl</groupId><artifactId>querydsl-jpa</artifactId>
      <classifier>jakarta</classifier></dependency>
  </dependencies></project>"""})
        sm.fix_third_party(pr.root)
        pom = pr["pom.xml"]
        self.assertIn("<artifactId>querydsl-apt</artifactId><version>5.1.0</version><classifier>jakarta</classifier>", pom)
        self.assertIn("<version>5.1.0</version>\n      <classifier>jakarta</classifier>", pom)   # repaired: classified needs a version
        self.assertEqual(sm.fix_third_party(pr.root), [])
        pr.close()


class CustomDialectTest(unittest.TestCase):
    DIALECT = """
        package at.x;

        import java.sql.Types;
        import org.hibernate.dialect.DB2390Dialect;
        import org.hibernate.type.StandardBasicTypes;

        public class CustomDb2390Dialect extends DB2390Dialect {

            public CustomDb2390Dialect() {
                registerHibernateType(Types.BIGINT, StandardBasicTypes.LONG.getName());
                // enum domains mit l\u00e4nge 1 kommen als char
                registerHibernateType(Types.CHAR, 1, StandardBasicTypes.STRING.getName());
            }

            @Override
            public boolean supportsSequences() {
                return %s;
            }
        }
        """
    F = "src/main/java/at/x/CustomDb2390Dialect.java"

    def test_db2390_to_luw(self):
        pr = Project({self.F: self.DIALECT % "true",
                      "src/main/resources/application.properties": "spring.jpa.database-platform=org.hibernate.dialect.DB2390Dialect\n"})
        changes, todo = sm.fix_custom_dialects(pr.root, "luw")
        j = pr[self.F]
        self.assertTrue(changes)
        self.assertEqual(todo, [])
        self.assertIn("import org.hibernate.dialect.DB2Dialect;", j)
        self.assertIn("extends DB2Dialect {", j)
        self.assertNotIn("DB2390", j.replace("CustomDb2390Dialect", ""))
        self.assertNotIn("registerHibernateType", j)
        self.assertNotIn("StandardBasicTypes", j)
        self.assertNotIn("supportsSequences", j)
        self.assertNotIn("public CustomDb2390Dialect()", j)        # constructor only registered types
        self.assertIn("public JdbcType resolveSqlTypeDescriptor(String columnTypeName, int jdbcTypeCode, int precision, int scale,", j)
        # length-specific rule first, the comment moves along
        self.assertLess(j.index("Types.CHAR && precision <= 1"), j.index("Types.BIGINT)"))
        self.assertLess(j.index("// enum domains"), j.index("Types.CHAR && precision <= 1"))
        self.assertIn("if (jdbcTypeCode == Types.CHAR && precision <= 1) {\n            return CHAR_AS_STRING;", j)
        self.assertIn("(jdbcTypeCode == Types.VARCHAR || jdbcTypeCode == Types.NVARCHAR) && precision <= 1", j)
        self.assertIn("private static final JdbcType CHAR_AS_STRING = new CharJdbcType() {", j)
        self.assertIn("public JavaType<?> getRecommendedJavaType(", j)            # Hibernate 7
        self.assertIn("public <T> JavaType<T> getJdbcRecommendedJavaTypeMapping(", j)   # Hibernate 6
        self.assertIn("import org.hibernate.type.descriptor.jdbc.spi.JdbcTypeRegistry;", j)
        self.assertEqual(sm.fix_custom_dialects(pr.root, "luw"), ([], []))
        sm.fix_hibernate_props(pr.root, "luw")
        self.assertIn("org.hibernate.dialect.DB2Dialect\n", pr["src/main/resources/application.properties"])
        pr.close()

    def test_default_keeps_platform_and_no_sequences(self):
        pr = Project({self.F: self.DIALECT % "false",
                      "src/main/resources/application.properties": "a=org.hibernate.dialect.DB2390Dialect\n"
                                                                     "b=org.hibernate.dialect.DB2400Dialect\n"
                                                                     "c=org.hibernate.dialect.DB297Dialect\n"
                                                                     "d=org.hibernate.dialect.PostgreSQL95Dialect\n"
                                                                     "e=org.hibernate.dialect.H2Dialect\n"})
        sm.fix_custom_dialects(pr.root)
        j = pr[self.F]
        self.assertIn("extends DB2zDialect {", j)
        self.assertIn("public SequenceSupport getSequenceSupport() {", j)
        self.assertIn("return NoSequenceSupport.INSTANCE;", j)
        self.assertIn("import org.hibernate.dialect.sequence.NoSequenceSupport;", j)
        sm.fix_hibernate_props(pr.root)
        self.assertEqual(pr["src/main/resources/application.properties"].split(), [
            "a=org.hibernate.dialect.DB2zDialect", "b=org.hibernate.dialect.DB2iDialect", "c=org.hibernate.dialect.DB2Dialect",
            "d=org.hibernate.dialect.PostgreSQLDialect", "e=org.hibernate.dialect.H2Dialect"])
        # the platform changed later (z/OS -> LUW): update moves the already migrated class
        sm.fix_custom_dialects(pr.root, "luw")
        self.assertIn("extends DB2Dialect {", pr[self.F])
        pr.close()

    def test_repairs_dialect_converted_by_2_2(self):
        old = """
            package at.x;

            import java.sql.Types;
            import org.hibernate.dialect.DB2Dialect;
            import org.hibernate.type.descriptor.jdbc.JdbcType;
            import org.hibernate.type.descriptor.jdbc.spi.JdbcTypeRegistry;

            public class CustomDb2390Dialect extends DB2Dialect {

                @Override
                public JdbcType resolveSqlTypeDescriptor(String columnTypeName, int jdbcTypeCode, int precision, int scale,
                        JdbcTypeRegistry jdbcTypeRegistry) {
                    if (jdbcTypeCode == Types.CHAR && precision <= 1) {
                        return jdbcTypeRegistry.getDescriptor(Types.VARCHAR);
                    }
                    return super.resolveSqlTypeDescriptor(columnTypeName, jdbcTypeCode, precision, scale, jdbcTypeRegistry);
                }
            }
            """
        pr = Project({self.F: old})
        changes, _ = sm.fix_custom_dialects(pr.root, "luw")
        j = pr[self.F]
        self.assertTrue(changes)
        self.assertNotIn("getDescriptor(Types.VARCHAR)", j)
        self.assertIn("return CHAR_AS_STRING;", j)
        self.assertIn("return VARCHAR_AS_STRING;", j)
        self.assertIn("import org.hibernate.type.descriptor.jdbc.CharJdbcType;", j)
        self.assertEqual(sm.fix_custom_dialects(pr.root, "luw"), ([], []))
        pr.close()

    def test_unported_api_is_reported(self):
        pr = Project({"src/main/java/a/D.java": """
            package a;
            import java.sql.Types;
            import org.hibernate.dialect.PostgreSQL95Dialect;
            public class D extends PostgreSQL95Dialect {
                public D() { registerColumnType(Types.OTHER, "jsonb"); }
            }
            """})
        changes, todo = sm.fix_custom_dialects(pr.root)
        self.assertIn("extends PostgreSQLDialect", pr["src/main/java/a/D.java"])
        self.assertTrue(any("registerColumnType" in x for x in todo))
        pr.close()


class Boot3ApiFixTest(unittest.TestCase):
    def test_source_codemods(self):
        pr = Project({
            "src/main/java/a/Ws.java": """
                package a;
                import org.apache.hc.client5.http.impl.classic.HttpClients;
                import org.apache.hc.client5.http.ssl.NoopHostnameVerifier;
                class Ws {
                  Object c(javax.net.ssl.SSLContext ctx) {
                    return HttpClients.custom()
                        .setSSLContext(ctx)
                        .setSSLHostnameVerifier(NoopHostnameVerifier.INSTANCE)
                        .build();
                  }
                }
                """,
            "src/main/java/a/Sec.java": """
                package a;
                class Sec {
                  void c(org.springframework.security.config.annotation.web.builders.HttpSecurity http) throws Exception {
                    http.headers(h -> h.xssProtection(x -> x.xssProtectionEnabled(true).block(true)));
                  }
                }
                """,
            "src/main/java/a/Eh.java": """
                package a;
                import java.io.IOException;
                import org.springframework.http.HttpStatus;
                import org.springframework.http.client.ClientHttpResponse;
                import org.springframework.web.client.DefaultResponseErrorHandler;
                class Eh extends DefaultResponseErrorHandler {
                  @Override
                  public void handleError(ClientHttpResponse response) throws IOException {
                    handleError(response, HttpStatus.BAD_REQUEST);
                  }
                  @Override
                  protected void handleError(ClientHttpResponse response, HttpStatus statusCode) throws IOException {
                    if (statusCode.series() == HttpStatus.Series.CLIENT_ERROR) {
                      return;
                    }
                    super.handleError(response, statusCode);
                  }
                }
                """})
        sm.fix_httpclient5_ssl(pr.root)
        ws = pr["src/main/java/a/Ws.java"]
        self.assertIn(".setConnectionManager(PoolingHttpClientConnectionManagerBuilder.create().setSSLSocketFactory("
                      "SSLConnectionSocketFactoryBuilder.create().setSslContext(ctx).setHostnameVerifier(NoopHostnameVerifier.INSTANCE)"
                      ".build()).build())\n        .build();", ws)
        self.assertNotIn("setSSLContext", ws)
        self.assertNotIn("setSSLHostnameVerifier", ws)
        head = "package a;\nimport org.apache.hc.client5.http.impl.classic.HttpClients;\nclass X {\n    Object c() {\n        return "
        for chain, want in (
                ("HttpClients.custom()\n            .setSSLHostnameVerifier(v)\n            .build();",
                 ".setSSLSocketFactory(SSLConnectionSocketFactoryBuilder.create().setHostnameVerifier(v).build()).build())\n            .build();"),
                ("HttpClients.custom().setSSLHostnameVerifier(v).setSSLContext(ctx).build();",
                 "SSLConnectionSocketFactoryBuilder.create().setSslContext(ctx).setHostnameVerifier(v).build()).build()).build();"),
                ("HttpClients.custom()\n            .setSSLContext(ctx)\n            .setConnectionManager(cm)\n"
                 "            .setSSLHostnameVerifier(v)\n            .build();",
                 "return HttpClients.custom()\n            .setConnectionManager(cm)\n            .build();")):
            one = Project({"src/main/java/a/X.java": head + chain + "\n    }\n}\n"})
            ch, td = sm.fix_httpclient5_ssl(one.root)
            self.assertIn(want, one["src/main/java/a/X.java"])
            self.assertNotIn("setSSLHostnameVerifier", one["src/main/java/a/X.java"])
            self.assertEqual((1, []), (len(ch), td))
            self.assertEqual(([], []), sm.fix_httpclient5_ssl(one.root))
            one.close()
        sm.fix_xss_block(pr.root)
        self.assertIn("x -> x.headerValue(XXssProtectionHeaderWriter.HeaderValue.ENABLED_MODE_BLOCK))", pr["src/main/java/a/Sec.java"])
        sm.fix_response_error_handler(pr.root)
        eh = pr["src/main/java/a/Eh.java"]
        self.assertIn("protected void handleError(ClientHttpResponse response, HttpStatusCode httpStatusCode, URI url, HttpMethod method)", eh)
        self.assertIn("HttpStatus statusCode = HttpStatus.valueOf(httpStatusCode.value());", eh)   # series() needs HttpStatus
        self.assertIn("super.handleError(response, statusCode, url, method);", eh)
        self.assertIn("handleError(response, HttpStatus.BAD_REQUEST, null, null);", eh)
        self.assertIn("import java.net.URI;", eh)
        for f in (sm.fix_xss_block, sm.fix_response_error_handler):
            self.assertEqual(f(pr.root), [])
        self.assertEqual(sm.fix_httpclient5_ssl(pr.root), ([], []))
        pr.close()

    def test_autofix_from_german_maven_log(self):
        pr = Project({
            "src/main/java/a/T.java": """
                package a;
                import java.time.LocalDateTime;
                import java.util.Date;
                class T {
                  Date end(org.springframework.batch.core.JobExecution e) {
                    return e.getEndTime();
                  }
                  long d(LocalDateTime jobExecEndTime) {
                    return jobExecEndTime.getTime();
                  }
                }
                """,
            "src/main/java/a/C.java": """
                package a;
                import org.springframework.context.annotation.Configuration;
                @Configuration
                public class C {

                  Object p() {
                    return new ProviderBean();
                  }
                }
                """,
            "src/main/java/a/S.java": """
                package a;
                class S extends org.apache.pdfbox.text.PDFTextStripper {
                  S() throws java.io.IOException {
                    addOperator(
                      new OperatorProcessor() {
                      });
                  }
                }
                """})
        f = lambda n: str(pr.root / "src/main/java/a" / n)
        log = pr.root / "build.log"
        log.write_text(f"""[ERROR] COMPILATION ERROR :
[ERROR] {f("T.java")}:[6,24] Inkompatible Typen: java.time.LocalDateTime kann nicht in java.util.Date konvertiert werden
[ERROR] {f("T.java")}:[9,26] Symbol nicht gefunden
  Symbol: Methode getTime()
  Ort: Variable jobExecEndTime von Typ java.time.LocalDateTime
[ERROR] {f("C.java")}:[7,12] Konstruktor ProviderBean in Klasse a.ProviderBean kann nicht auf die angegebenen Typen angewendet werden.
  Erforderlich: jakarta.persistence.EntityManager
  Ermittelt:    keine Argumente
  Grund: Liste der tats\u00e4chlichen Argumente hat eine andere L\u00e4nge als die der formalen Argumente
[ERROR] {f("S.java")}:[5,7] Konstruktor OperatorProcessor in Klasse org.apache.pdfbox.contentstream.operator.OperatorProcessor kann nicht auf die angegebenen Typen angewendet werden.
  Erforderlich: org.apache.pdfbox.contentstream.PDFStreamEngine
  Ermittelt:    keine Argumente
[ERROR] {f("T.java")}:[6,24] Inkompatible Typen: java.time.LocalDateTime kann nicht in java.util.Date konvertiert werden
""", encoding="utf-8")
        changes = sm.autofix_compile_errors(pr.root, log)
        self.assertEqual(len(changes), 3)
        self.assertIsNone(sm._expr_span("return e.getEndTime();", 12))         # mid-identifier column: no edit
        t = pr["src/main/java/a/T.java"]
        self.assertIn("return Date.from(e.getEndTime().atZone(ZoneId.systemDefault()).toInstant());", t)   # once, despite the repeat
        self.assertIn("return jobExecEndTime.atZone(ZoneId.systemDefault()).toInstant().toEpochMilli();", t)
        self.assertIn("import java.time.ZoneId;", t)
        c = pr["src/main/java/a/C.java"]
        self.assertIn("public class C {\n  @PersistenceContext\n  private EntityManager entityManager;\n\n  Object p()", c)
        self.assertIn("return new ProviderBean(entityManager);", c)
        self.assertIn("import jakarta.persistence.PersistenceContext;", c)
        self.assertIn("new OperatorProcessor(S.this) {", pr["src/main/java/a/S.java"])
        pr.close()


class WiringGuardTest(unittest.TestCase):
    OUTER = """
        package a;

        import org.springframework.boot.autoconfigure.domain.EntityScan;
        import org.springframework.context.annotation.Bean;
        import org.springframework.context.annotation.Configuration;
        import org.springframework.context.annotation.Profile;

        @Configuration
        public class PersistenceConfig {

          @Bean
          Object a() { return 1; }

          @Configuration
          @Profile("hibernate")
          @EntityScan(basePackages = {"a.domain", "a.other"})
          static class HibernateConfig {
            @Bean
            Object obsolete(LegacyConfigurer c) { return c; }
          }
        }
        """

    def test_restores_nested_and_top_level_classes_member_free(self):
        pr = Project({"src/main/java/a/PersistenceConfig.java": self.OUTER,
                      "src/main/java/a/ScanConfig.java": """
                        package a;
                        import org.springframework.context.annotation.ComponentScan;
                        import org.springframework.context.annotation.Configuration;
                        @Configuration
                        @ComponentScan("a.web")
                        public class ScanConfig {
                          Object x(LegacyConfigurer c) { return c; }
                        }
                        """,
                      "src/main/java/a/Moved.java": """
                        package a;
                        @org.springframework.context.annotation.Configuration
                        @org.springframework.data.jpa.repository.config.EnableJpaRepositories("a.repo")
                        public class Moved {}
                        """})
        before = sm.wiring_snapshot(pr.root)
        self.assertEqual(len(before), 3)
        # a recipe deletes the nested class (one obsolete @Bean), the whole ScanConfig file, and moves @EnableJpaRepositories
        outer = pr["src/main/java/a/PersistenceConfig.java"]
        s = outer.index("  @Configuration\n  @Profile")
        e = outer.rindex("\n  }\n") + 5                          # the nested class's closing brace
        (pr.root / "src/main/java/a/PersistenceConfig.java").write_text(outer[:s] + outer[e:], encoding="utf-8")
        (pr.root / "src/main/java/a/ScanConfig.java").unlink()
        (pr.root / "src/main/java/a/Moved.java").write_text(
            "package a;\n@org.springframework.context.annotation.Configuration\npublic class Moved {}\n", encoding="utf-8")
        (pr.root / "src/main/java/a/App.java").write_text(
            "package a;\n@org.springframework.data.jpa.repository.config.EnableJpaRepositories(\"a.repo\")\n"
            "@org.springframework.boot.autoconfigure.SpringBootApplication\npublic class App {}\n", encoding="utf-8")
        changes, todo = sm.guard_wiring(pr.root, before)
        self.assertEqual(todo, [])
        self.assertEqual(len(changes), 2, changes)             # the moved annotation is not restored
        o = pr["src/main/java/a/PersistenceConfig.java"]
        self.assertIn('  @Configuration\n  @Profile("hibernate")\n  @EntityScan(basePackages = {"a.domain", "a.other"})\n'
                      '  static class HibernateConfig {\n  }\n}', o)
        self.assertNotIn("obsolete", o)
        self.assertIn("Object a()", o)
        sc = pr["src/main/java/a/ScanConfig.java"]
        self.assertIn('@Configuration\n@ComponentScan("a.web")\npublic class ScanConfig {\n}', sc)
        self.assertIn("import org.springframework.context.annotation.ComponentScan;", sc)
        self.assertNotIn("LegacyConfigurer", sc)
        self.assertEqual(sm.guard_wiring(pr.root, before), ([], []))
        pr.close()

    def test_annotation_removed_from_surviving_class(self):
        pr = Project({"src/main/java/a/PersistenceConfig.java": self.OUTER})
        before = sm.wiring_snapshot(pr.root)
        f = pr.root / "src/main/java/a/PersistenceConfig.java"
        f.write_text(pr["src/main/java/a/PersistenceConfig.java"].replace('  @EntityScan(basePackages = {"a.domain", "a.other"})\n', ""),
                     encoding="utf-8")
        changes, _ = sm.guard_wiring(pr.root, before)
        self.assertEqual(len(changes), 1)
        self.assertIn('@Profile("hibernate")\n  @EntityScan(basePackages = {"a.domain", "a.other"})\n  static class HibernateConfig {\n'
                      '    @Bean', pr["src/main/java/a/PersistenceConfig.java"])
        pr.close()


class LibraryApiAutofixTest(unittest.TestCase):
    def test_catch_removal_and_unwrap(self):
        src = ("class A {\n  void r(java.io.InputStream in) throws java.io.IOException {\n    try {\n      in.read();\n"
               "    } catch (OldEx ex) {\n      throw new IllegalStateException(ex);\n    }\n    try {\n      in.read();\n"
               "    } catch (java.io.IOException ex) {\n      throw ex;\n    } catch (IllegalStateException | OldEx ex) {\n"
               "      throw ex;\n    } finally {\n      in.close();\n    }\n  }\n}\n")
        i = src.index("catch (OldEx")
        out, _ = sm._remove_catch(src, i, "OldEx")
        self.assertIn("  void r(java.io.InputStream in) throws java.io.IOException {\n    in.read();\n    try {", out)
        j = out.index("| OldEx") + 2
        out2, _ = sm._remove_catch(out, j, "OldEx")
        self.assertIn("catch (IllegalStateException ex)", out2)
        k = out2.index("catch (IllegalStateException")
        out3, _ = sm._remove_catch(out2, k, "IllegalStateException")
        self.assertIn("    } catch (java.io.IOException ex) {\n      throw ex;\n    } finally {", out3)

    def test_class_index_moved(self):
        idx = sm.ClassIndex([])
        idx.names = {"LocalServerPort": {"org.springframework.boot.test.web.server.LocalServerPort"},
                     "Foo": {"x.a.Foo", "x.b.Foo"}}
        self.assertEqual(idx.moved("org.springframework.boot.web.server.LocalServerPort"),
                         "org.springframework.boot.test.web.server.LocalServerPort")
        self.assertIsNone(idx.moved("x.c.Foo"))                # ambiguous: no guess

    def test_pdfbox_liquibase_timestamp(self):
        text = ("import java.sql.Timestamp;\nclass D {\n  Object p(java.io.InputStream in) throws Exception {\n"
                "    e.setCreated(Timestamp.valueOf(now));\n    l.setLabelFilter(props.getLabels());\n"
                "    return PDDocument.load(in);\n  }\n}\n")
        imps = set()
        i = text.index("PDDocument.load") + len("PDDocument")
        out, _ = sm._fix_at(text, i, "Symbol nicht gefunden\nSymbol: Methode load(java.io.InputStream)\nOrt: Klasse org.apache.pdfbox.pdmodel.PDDocument", imps, [])
        self.assertIn("return Loader.loadPDF(new RandomAccessReadBuffer(in));", out)
        i = out.index(".getLabels")
        out, _ = sm._fix_at(out, i, "Symbol nicht gefunden\nSymbol: Methode getLabels()\nOrt: Variable props von Typ "
                                    "org.springframework.boot.autoconfigure.liquibase.LiquibaseProperties", imps, [])
        i = out.index("(props.getLabelFilter") + len("(props.getLabelFilter")
        out, _ = sm._fix_at(out, i, "Inkompatible Typen: java.util.List<java.lang.String> kann nicht in java.lang.String konvertiert werden", imps, [])
        self.assertIn("l.setLabelFilter(StringUtils.collectionToCommaDelimitedString(props.getLabelFilter()));", out)
        i = out.index("(now)")
        out, _ = sm._fix_at(out, i, "Inkompatible Typen: java.sql.Timestamp kann nicht in java.time.LocalDateTime konvertiert werden", imps, [])
        self.assertIn("e.setCreated(now);", out)
        # List -> String only for the Liquibase getters
        self.assertIsNone(sm._fix_at("x = names();", 9, "Inkompatible Typen: java.util.List<java.lang.String> kann nicht in java.lang.String konvertiert werden", set(), []))


class JpqlTemporalLiteralTest(unittest.TestCase):
    def test_typed_literals_only_for_temporal_attributes(self):
        pr = Project({
            "src/main/java/a/Unternehmen.java": """
                package a;
                import jakarta.persistence.*;
                import java.util.List;
                @Entity
                public class Unternehmen {
                  @Id private Long id;
                  private String gruendungText;
                  @OneToMany(mappedBy = "u") private List<Zeitraum> zeitraeume;
                }
                """,
            "src/main/java/a/Zeitraum.java": """
                package a;
                import jakarta.persistence.*;
                import java.time.LocalDate;
                @Entity
                public class Zeitraum extends Basis {
                  @Id private Long id;
                  private LocalDate datumVonFachlich;
                  @Temporal(TemporalType.DATE) private java.util.Date alt;
                }
                """,
            "src/main/java/a/Basis.java": """
                package a;
                @jakarta.persistence.MappedSuperclass
                public abstract class Basis { private java.time.LocalDateTime geaendertAm; }
                """,
            "src/main/java/a/Repo.java": """
                package a;
                interface Repo {
                  @Query(" SELECT unt FROM Unternehmen unt join unt.zeitraeume zr"
                      + " where zr.datumVonFachlich = '0002-01-01' and unt.gruendungText = '2020-05-05'"
                      + " and '2001-01-01' < zr.alt and zr.geaendertAm >= '2024-01-01 10:15'")
                  java.util.List<Unternehmen> q();
                  @Query(value = "select * from x where d = '2020-01-01'", nativeQuery = true)
                  java.util.List<Unternehmen> n();
                }
                """})
        sm.fix_jpql_temporal_literals(pr.root)
        r = pr["src/main/java/a/Repo.java"]
        self.assertIn("zr.datumVonFachlich = {d '0002-01-01'}", r)
        self.assertIn("unt.gruendungText = '2020-05-05'", r)          # a String attribute keeps its string
        self.assertIn("{d '2001-01-01'} < zr.alt", r)                 # java.util.Date with @Temporal(DATE)
        self.assertIn("zr.geaendertAm >= {ts '2024-01-01 10:15:00'}", r)   # inherited from the mapped superclass
        self.assertIn("d = '2020-01-01'", r)                          # native SQL untouched
        self.assertEqual(sm.fix_jpql_temporal_literals(pr.root), [])
        pr.close()


class RuntimeDiagnosisTest(unittest.TestCase):
    def test_placeholder_value_derived_and_bean_profile_reported(self):
        pr = Project({
            "app/src/main/java/a/App.java": "package a;\n@SpringBootApplication\npublic class App {}\n",
            "app/src/main/resources/application.properties": "spring.batch.table-prefix=URV.BATCH_\nspring.profiles.active=prod\n",
            "app/pom.xml": "<project><artifactId>app</artifactId></project>",
            "app/src/main/java/a/Cfg.java": """
                package a;
                @Configuration
                @Profile("tomcat")
                class Cfg {
                  @Bean
                  TokenService tokenService() { return null; }
                }
                """})
        log = ("Caused by: java.lang.IllegalArgumentException: Could not resolve placeholder 'spring.batch.jdbc.table-prefix' "
               "in value \"${spring.batch.jdbc.table-prefix}\"\n"
               "Parameter 0 of method securityFilter in com.corp.lib.CorpAutoConfiguration required a bean of type "
               "'com.corp.lib.TokenService' that could not be found.\n")
        changes, todo, env = sm.diagnose_context_failure(pr.root, log, [], [])
        self.assertFalse(env)
        self.assertIn("spring.batch.jdbc.table-prefix=URV.BATCH_", pr["app/src/main/resources/application.properties"])
        self.assertIn("derived from the existing spring.batch.table-prefix", changes[0])
        self.assertEqual(len(todo), 1)
        self.assertIn("only declared under a profile that is not active (active: prod)", todo[0])
        self.assertIn("app/src/main/java/a/Cfg.java under @Profile(tomcat)", todo[0])
        self.assertIn("spring.profiles.include=tomcat", todo[0])
        pr.close()

    def test_known_default_and_environment_problem(self):
        self.assertEqual(sm._derive_value("spring.batch.jdbc.table-prefix", {}, {})[0], "BATCH_")
        self.assertEqual(sm._derive_value("x.y", {}, {"x.y": "5"})[0], "5")
        pr = Project({"src/main/java/a/App.java": "package a;\n@SpringBootApplication\nclass App {}\n"})
        _, todo, env = sm.diagnose_context_failure(pr.root, "Failed to obtain JDBC Connection; Connection refused", [], [])
        self.assertTrue(env)
        self.assertEqual(todo, [])
        pr.close()


class ProviderProfileTest(unittest.TestCase):
    def test_conversion_idempotent_and_comments_are_not_config(self):
        pr = Project({"src/main/java/a/JpaConfig.java": """
                package a;
                class JpaConfig {
                  void f(java.util.Map<String, Object> m) {
                    m.put("openjpa.Log", "DefaultLevel=WARN");
                  }
                }
                """,
                      "src/main/resources/META-INF/persistence.xml":
                          '<persistence>\n  <persistence-unit name="x">\n'
                          '    <provider>org.apache.openjpa.persistence.PersistenceProviderImpl</provider>\n    <properties>\n'
                          '      <property name="openjpa.Log" value="SQL=TRACE"/>\n    </properties>\n  </persistence-unit>\n</persistence>\n'})
        before = sm.jpa_provider_profiles(pr.root)
        sm.migrate_openjpa(pr.root)
        once = pr["src/main/java/a/JpaConfig.java"]
        self.assertEqual(sm.migrate_openjpa(pr.root)[0], [])        # a second run (update) changes nothing
        self.assertEqual(pr["src/main/java/a/JpaConfig.java"], once)
        self.assertFalse([t for t in sm.check_provider_profiles(pr.root, before) if t.startswith("BLOCKING")])
        pr.close()

    def test_profile_split_detected_and_checked_after_conversion(self):
        pr = Project({
            "src/main/java/a/OpenJpaConfig.java": """
                package a;
                import org.springframework.orm.jpa.vendor.OpenJpaVendorAdapter;
                @Configuration
                @Profile("!hibernate")
                public class OpenJpaConfig {
                  @Bean OpenJpaVendorAdapter adapter() { return new OpenJpaVendorAdapter(); }
                }
                """,
            "src/main/java/a/HibernateConfig.java": """
                package a;
                import org.springframework.orm.jpa.vendor.HibernateJpaVendorAdapter;
                @Configuration
                @Profile("hibernate")
                @EntityScan("a.domain")
                public class HibernateConfig {
                  @Bean HibernateJpaVendorAdapter adapter() { return new HibernateJpaVendorAdapter(); }
                }
                """,
            "src/main/resources/application-prod.properties": "spring.jpa.properties.openjpa.Log=SQL=TRACE\n"})
        before = sm.jpa_provider_profiles(pr.root)
        self.assertIn("OpenJPA", before["!hibernate"])
        self.assertIn("Hibernate", before["hibernate"])
        self.assertIn("OpenJPA", before["prod"])
        table = "\n".join(sm.render_provider_profiles(before))
        self.assertIn("| `!hibernate` | OpenJPA |", table)
        sm.openjpa_spring_adapters(pr.root)                     # what the stage does to the adapters ...
        todo = sm.check_provider_profiles(pr.root, before)
        self.assertTrue(any(t.startswith("BLOCKING: profile `prod` still configures OpenJPA") for t in todo), todo)
        sm.openjpa_config_properties(pr.root)                   # ... and to openjpa.* keys in every profile's config
        prod = pr["src/main/resources/application-prod.properties"]
        self.assertFalse([l for l in prod.splitlines() if "openjpa" in l and not l.startswith("#")], prod)
        self.assertIn("logging.level.org.hibernate.SQL", prod)           # the TODO says what replaces it
        todo = sm.check_provider_profiles(pr.root, before)
        self.assertFalse([t for t in todo if t.startswith("BLOCKING")], todo)
        self.assertTrue(any("merge the profile-gated JPA configurations" in t for t in todo))
        self.assertNotIn("!hibernate", " ".join(t for t in todo if t.startswith("BLOCKING")))
        pr.close()


class OpenJpaSemanticsTest(unittest.TestCase):
    FILES = {
        "core/pom.xml": "<project><artifactId>core</artifactId></project>",
        "core/src/main/java/at/x/core/model/Firma.java": "package at.x.core.model;\n@Entity\npublic class Firma {}\n",
        "core/src/main/java/at/x/core/model/sub/Person.java": "package at.x.core.model.sub;\n@Entity\npublic class Person {}\n",
        "core/src/main/resources/META-INF/services/org.hibernate.integrator.spi.Integrator": "com.other.ExistingIntegrator\n",
        "web/pom.xml": "<project><artifactId>web</artifactId></project>",
        "web/src/main/java/at/x/web/App.java": "package at.x.web;\n@SpringBootApplication\npublic class App {}\n",
    }

    def test_missing_references_null_option(self):
        pr = Project(dict(self.FILES))
        base = "core/src/main/java/at/x/core/model/hibernate/OpenJpaSemanticsIntegrator.java"
        sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners")
        self.assertNotIn("ignoreNotFound", pr[base])                                   # default: Hibernate's behaviour
        sm.fix_openjpa_semantics(pr.root, "2.7", "null", compat="listeners")
        integrator = pr[base]
        self.assertIn("int references = ignoreNotFound(entity.getPropertyIterator());", integrator)
        self.assertIn("entity.setDynamicUpdate(true);", integrator)          # an UPDATE must not write null over the id of a missing row
        self.assertIn("private static int ignoreNotFound(Iterator<?> properties) {", integrator)
        self.assertIn("import java.util.Iterator;", integrator)
        self.assertNotIn("{{", integrator)
        self.assertEqual(sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners"), ([], []))            # kept without the option
        sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")                                         # Boot 3 stage keeps it, 6/7 API
        integrator = pr[base]
        self.assertIn("for (Join join : entity.getJoins()) {", integrator)
        self.assertIn("private static int ignoreNotFound(List<Property> properties) {", integrator)
        self.assertIn("import org.hibernate.mapping.Property;", integrator)
        sm.fix_openjpa_semantics(pr.root, "3.5", "exception", compat="listeners")
        self.assertNotIn("ignoreNotFound", pr[base])
        pr.close()

    def test_generated_once_in_the_entity_module_and_switched_to_hibernate6(self):
        pr = Project(dict(self.FILES))
        changes, todo = sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners")
        base = "core/src/main/java/at/x/core/model/hibernate/"
        listener, integrator = pr[base + "OpenJpaInsertStateListener.java"], pr[base + "OpenJpaSemanticsIntegrator.java"]
        self.assertIn("package at.x.core.model.hibernate;", listener)
        self.assertIn("Hibernate 5.6", listener)
        self.assertIn("persister.getPropertyValues(entity)", listener)
        self.assertIn("SessionFactoryServiceRegistry serviceRegistry) {", integrator)
        svc = pr["core/src/main/resources/META-INF/services/org.hibernate.integrator.spi.Integrator"]
        self.assertEqual(svc.split(), ["com.other.ExistingIntegrator", "at.x.core.model.hibernate.OpenJpaSemanticsIntegrator"])
        self.assertIn("hibernate.check_nullability=false", pr["core/src/main/resources/hibernate.properties"])
        self.assertFalse(pr.exists("web/src/main/resources/hibernate.properties"))
        self.assertEqual(sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners"), ([], []))           # idempotent
        changes, _ = sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")                            # Boot 3 stage: Hibernate 6/7 variant
        self.assertEqual(len(changes), 6)                  # insert, merge, persist, load, removed references listener, integrator
        load = pr[base + "OpenJpaLoadEventListener.java"]
        self.assertIn("loadType == LoadEventListener.INTERNAL_LOAD_NULLABLE", load)
        self.assertIn("public class OpenJpaLoadEventListener implements LoadEventListener {", load)   # wraps any LOAD listeners
        self.assertIn("delegate.onLoad(event, loadType);", load)
        self.assertIn("source.getFactory().getMappingMetamodel().getEntityDescriptor(event.getEntityClassName())", load)
        self.assertIn("import org.hibernate.event.spi.MergeContext;", pr[base + "OpenJpaMergeEventListener.java"])
        self.assertIn("protected void entityIsPersistent(MergeEvent event, MergeContext copyCache)",
                      pr[base + "OpenJpaMergeEventListener.java"])
        merge = pr[base + "OpenJpaMergeEventListener.java"]
        self.assertIn("useMergedCopies(source, persister, entity, copyCache);", merge)   # no second INSERT of new elements
        self.assertIn("list.set(i, copy);", merge)
        self.assertIn("types[i].replace(value, value, source, entity, copies);", merge)  # queued adds of unloaded collections
        self.assertIn("new MergeContext(event.getSession(), ALLOW_COPIES)", merge)  # several copies of a row
        persist = pr[base + "OpenJpaPersistEventListener.java"]
        self.assertIn("public void onPersist(PersistEvent event, PersistContext createCache)", persist)
        self.assertIn("ForeignKeys.isTransient(persister.getEntityName(), entity, null, source)", persist)
        integrator = pr[base + "OpenJpaSemanticsIntegrator.java"]
        self.assertIn("entity.setDynamicUpdate(true);", integrator)                       # UPDATE only changed columns
        self.assertIn("replaceDefaultPersist(registry);", integrator)
        self.assertIn("replaceDefaultLoad(registry);", integrator)
        listener = pr[base + "OpenJpaInsertStateListener.java"]
        self.assertIn("persister.getValues(entity)", listener)
        self.assertIn("getPersistenceContextInternal()", listener)
        self.assertIn("BootstrapContext bootstrapContext, SessionFactoryImplementor sessionFactory) {", pr[base + "OpenJpaSemanticsIntegrator.java"])
        self.assertEqual(pr["core/src/main/resources/META-INF/services/org.hibernate.integrator.spi.Integrator"].count("OpenJpaSemanticsIntegrator"), 1)
        pr.close()

    def test_proxy_validation_resolver_only_with_bean_validation(self):
        files = dict(self.FILES)
        pr = Project(dict(files))
        sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners")
        self.assertFalse(pr.exists("core/src/main/resources/META-INF/validation.xml"))      # no Bean Validation in the project
        pr.close()
        files["core/src/main/java/at/x/core/model/Firma.java"] = ("package at.x.core.model;\nimport javax.validation.constraints.NotNull;\n"
                                                                 "@Entity\npublic class Firma { @NotNull String name; }\n")
        pr = Project(files)
        sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners")
        self.assertFalse(pr.exists("core/src/main/resources/META-INF/validation.xml"))      # nothing validates an entity by hand
        pr.close()
        files["core/src/main/java/at/x/core/model/Kind.java"] = ("package at.x.core.model;\nimport javax.validation.Valid;\n@Entity\n"
                                                                 "public class Kind { @Valid @ManyToOne private Firma firma; }\n")
        pr = Project(files)
        sm.fix_openjpa_semantics(pr.root, "2.7", compat="listeners")
        r = pr["core/src/main/java/at/x/core/model/hibernate/HibernateProxyAwareTraversableResolver.java"]
        self.assertIn("import javax.validation.TraversableResolver;", r)
        self.assertIn("if (traversableObject instanceof HibernateProxy) {\n            return false;", r)
        vx = pr["core/src/main/resources/META-INF/validation.xml"]
        self.assertIn("<traversable-resolver>at.x.core.model.hibernate.HibernateProxyAwareTraversableResolver</traversable-resolver>", vx)
        self.assertIn('version="2.0"', vx)
        sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")                                             # Boot 3: jakarta
        self.assertIn("import jakarta.validation.TraversableResolver;", pr["core/src/main/java/at/x/core/model/hibernate/HibernateProxyAwareTraversableResolver.java"])
        self.assertEqual(sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")[0], [])
        # generated classes that moved to another package: registrations follow
        vx = pr.root / "core/src/main/resources/META-INF/validation.xml"
        vx.write_text(pr["core/src/main/resources/META-INF/validation.xml"].replace("at.x.core.model.hibernate.", "old.pkg."), encoding="utf-8")
        svc = pr.root / "core/src/main/resources/META-INF/services/org.hibernate.integrator.spi.Integrator"
        svc.write_text("com.other.ExistingIntegrator\nold.pkg.OpenJpaSemanticsIntegrator\n", encoding="utf-8")
        sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")
        self.assertIn("<traversable-resolver>at.x.core.model.hibernate.HibernateProxyAwareTraversableResolver<", pr["core/src/main/resources/META-INF/validation.xml"])
        self.assertEqual(svc.read_text().split(), ["com.other.ExistingIntegrator", "at.x.core.model.hibernate.OpenJpaSemanticsIntegrator"])
        pr.close()

    def test_hand_written_or_unmarked_files_are_analyzed_and_regenerated(self):
        files = dict(self.FILES)
        base = "core/src/main/java/at/x/core/model/hibernate/"
        files[base + "OpenJpaInsertStateListener.java"] = "package at.x.core.model.hibernate;\nclass OpenJpaInsertStateListener { int mine; }\n"
        files[base + "OpenJpaSemanticsIntegrator.java"] = (       # half set up by hand, no 'Generated by' line
            "package at.x.core.model.hibernate;\n\nimport org.hibernate.integrator.spi.Integrator;\n\n"
            "public class OpenJpaSemanticsIntegrator implements Integrator {\n"
            "    public void integrate(Object m, Object b, Object sessionFactory) {\n"
            "        sessionFactory.getSessionFactoryOptions().setCheckNullability(false);\n    }\n}\n")
        files["core/src/main/java/at/x/core/model/Firma.java"] = ("package at.x.core.model;\n@Entity\npublic class Firma {\n"
                                                                 "  @Id @GeneratedValue(strategy = GenerationType.IDENTITY) Long id;\n}\n")
        files["web/src/main/resources/application.properties"] = "spring.jpa.properties.hibernate.check_nullability=true\n"
        pr = Project(files)
        self.assertTrue(sm.migrated_from_openjpa(pr.root))                      # by the class names, no marker needed
        changes, todo = sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")
        integrator = pr[base + "OpenJpaSemanticsIntegrator.java"]
        self.assertIn("setDynamicUpdate(true)", integrator)
        self.assertNotIn(sm.SEMANTICS_MARKER, integrator)                         # removed on purpose: stays out
        self.assertIn("import org.hibernate.event.spi.EventType;", integrator)
        msg = next(c for c in changes if "OpenJpaSemanticsIntegrator.java" in c)
        self.assertIn("re-created; it lacked:", msg)
        self.assertIn("dynamic-update", msg)
        self.assertNotIn("check_nullability switched off", msg)                    # that one it had
        self.assertTrue(any("OpenJpaInsertStateListener.java was regenerated" in t and "int mine;" in t for t in todo))
        self.assertTrue(any("check_nullability=true" in t and "switches it off" in t for t in todo))
        self.assertTrue(any("GenerationType.IDENTITY" in t for t in todo))
        # reformatted / comments changed / imports reordered: left alone
        reformatted = integrator.replace("    ", "  ").replace("// after ALL integrators", "// my comment")
        imports = sm._imports(reformatted)
        reformatted = reformatted.replace("import " + imports[0] + ";\n", "") + ""
        reformatted = reformatted.replace("import " + imports[1] + ";\n", "import " + imports[1] + ";\nimport " + imports[0] + ";\n")
        (pr.root / (base + "OpenJpaSemanticsIntegrator.java")).write_text(reformatted)
        self.assertEqual(sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners"), ([], [t for t in todo if "regenerated" not in t]))
        self.assertEqual(pr[base + "OpenJpaSemanticsIntegrator.java"], reformatted)
        pr.close()

    def test_registration_alone_marks_a_converted_branch(self):
        pr = Project({"src/main/resources/META-INF/services/org.hibernate.integrator.spi.Integrator": "a.b.OpenJpaSemanticsIntegrator\n"})
        self.assertTrue(sm.migrated_from_openjpa(pr.root))
        pr.close()

    def test_detects_openjpa_origin(self):
        pr = Project({"src/main/java/a/A.java": "package a;\n@TableGenerator(table = \"OPENJPA_SEQUENCE_TABLE\")\nclass A {}\n"})
        self.assertTrue(sm.migrated_from_openjpa(pr.root))
        pr.close()
        pr = Project({"src/main/java/a/A.java": "package a;\nclass A {}\n"})
        self.assertFalse(sm.migrated_from_openjpa(pr.root))
        pr.close()


class OpenJpaSpringSetupTest(unittest.TestCase):
    """How projects plug OpenJPA into Spring: each way has to end with HibernateJpaVendorAdapter - its dialect translates
    Hibernate's exceptions (a duplicate key stays a DataIntegrityViolationException)."""

    def project(self, files):
        pr = Project(files)
        self.addCleanup(pr.close)
        return pr

    def test_a_bare_provider_becomes_the_vendor_adapter(self):
        pr = self.project({"src/main/java/a/Cfg.java": """
            package a;
            import org.apache.openjpa.persistence.PersistenceProviderImpl;
            import org.springframework.orm.jpa.LocalContainerEntityManagerFactoryBean;
            class Cfg {
                LocalContainerEntityManagerFactoryBean emf() {
                    LocalContainerEntityManagerFactoryBean emf = new LocalContainerEntityManagerFactoryBean();
                    emf.setPersistenceProvider(new PersistenceProviderImpl());
                    return emf;
                }
            }
            """, "src/main/java/a/Cfg2.java": """
            package a;
            class Cfg2 {
                void emf(org.springframework.orm.jpa.LocalContainerEntityManagerFactoryBean emf) {
                    emf.setPersistenceProviderClass(org.apache.openjpa.persistence.PersistenceProviderImpl.class);
                }
            }
            """, "src/main/resources/ctx.xml": """<beans>
    <bean id="emf" class="org.springframework.orm.jpa.LocalContainerEntityManagerFactoryBean">
        <property name="persistenceProviderClass" value="org.apache.openjpa.persistence.PersistenceProviderImpl"/>
    </bean>
</beans>
""", "src/main/resources/ctx2.xml": """<beans>
    <property name="persistenceProvider"><bean class="org.apache.openjpa.persistence.PersistenceProviderImpl"/></property>
</beans>
"""})
        sm.openjpa_spring_adapters(pr.root)
        s = pr["src/main/java/a/Cfg.java"]
        self.assertIn("emf.setJpaVendorAdapter(new HibernateJpaVendorAdapter());", s)
        self.assertIn("import org.springframework.orm.jpa.vendor.HibernateJpaVendorAdapter;", s)
        self.assertNotIn("PersistenceProviderImpl", s)
        self.assertIn("emf.setJpaVendorAdapter(new HibernateJpaVendorAdapter());", pr["src/main/java/a/Cfg2.java"])
        adapter = '<bean class="org.springframework.orm.jpa.vendor.HibernateJpaVendorAdapter"/>'
        self.assertIn(f'<property name="jpaVendorAdapter">\n            {adapter}\n        </property>', pr["src/main/resources/ctx.xml"])
        self.assertIn(f'<property name="jpaVendorAdapter">{adapter}</property>', pr["src/main/resources/ctx2.xml"])
        self.assertEqual([], sm.openjpa_spring_adapters(pr.root))

    def test_own_copies_of_the_removed_spring_classes(self):
        pr = self.project({
            "src/main/java/a/jpa/OpenJpaVendorAdapter.java": """
                package a.jpa;
                import org.apache.openjpa.persistence.PersistenceProviderImpl;
                import org.springframework.orm.jpa.vendor.AbstractJpaVendorAdapter;
                public class OpenJpaVendorAdapter extends AbstractJpaVendorAdapter {
                    public OpenJpaDialect getJpaDialect() { return new OpenJpaDialect(); }
                }
                """,
            "src/main/java/a/jpa/OpenJpaDialect.java": """
                package a.jpa;
                import org.apache.openjpa.persistence.OpenJPAPersistence;
                public class OpenJpaDialect extends org.springframework.orm.jpa.DefaultJpaDialect {
                }
                """,
            "src/main/java/a/jpa/Same.java": "package a.jpa;\nclass Same {\n    Object a = new OpenJpaVendorAdapter();\n}\n",
            "src/main/java/a/Cfg.java": "package a;\nimport a.jpa.OpenJpaVendorAdapter;\nimport a.jpa.OpenJpaDialect;\nclass Cfg {\n"
                                        "    Object a = new OpenJpaVendorAdapter();\n    Object d = new OpenJpaDialect();\n}\n"})
        sm.openjpa_spring_adapters(pr.root)
        self.assertFalse(pr.exists("src/main/java/a/jpa/OpenJpaVendorAdapter.java"))
        self.assertFalse(pr.exists("src/main/java/a/jpa/OpenJpaDialect.java"))
        for f in ("src/main/java/a/jpa/Same.java", "src/main/java/a/Cfg.java"):
            self.assertIn("import org.springframework.orm.jpa.vendor.HibernateJpaVendorAdapter;", pr[f])
            self.assertIn("new HibernateJpaVendorAdapter()", pr[f])
            self.assertNotIn("OpenJpa", pr[f])
        self.assertIn("new HibernateJpaDialect()", pr["src/main/java/a/Cfg.java"])
        self.assertEqual([], sm.openjpa_spring_adapters(pr.root))

    def test_a_dictionary_is_no_dialect(self):
        pr = self.project({
            "src/main/java/a/WithUrDictionary.java": "package a;\npublic class WithUrDictionary extends org.apache.openjpa.jdbc.sql.DB2Dictionary {\n}\n",
            "src/main/java/a/Cfg.java": 'package a;\nclass Cfg {\n    void a(X adapter) {\n        adapter.setDatabasePlatform("db2");\n'
                                        '        adapter.setShowSql(true);\n        adapter.setDatabasePlatform(WithUrDictionary.class.getName());\n'
                                        '        adapter.setDatabasePlatform("org.hibernate.dialect.DB2Dialect");\n    }\n}\n',
            "src/main/resources/ctx.xml": '<bean>\n    <property name="databasePlatform" value="org.apache.openjpa.jdbc.sql.DB2Dictionary"/>\n'
                                          '    <property name="showSql" value="true"/>\n</bean>\n',
            "src/main/resources/application.properties": "spring.jpa.database-platform=org.apache.openjpa.jdbc.sql.DB2Dictionary\na=b\n",
            "src/main/resources/db.properties": "db.platform=org.apache.openjpa.jdbc.sql.OracleDictionary\n",
            "src/main/resources/application-x.yml": "spring:\n  jpa:\n    database-platform: org.hibernate.dialect.H2Dialect\n"})
        changes, todo = sm.openjpa_database_platform(pr.root)
        self.assertEqual('package a;\nclass Cfg {\n    void a(X adapter) {\n        adapter.setShowSql(true);\n'
                         '        adapter.setDatabasePlatform("org.hibernate.dialect.DB2Dialect");\n    }\n}\n', pr["src/main/java/a/Cfg.java"])
        self.assertEqual('<bean>\n    <property name="showSql" value="true"/>\n</bean>\n', pr["src/main/resources/ctx.xml"])
        self.assertEqual("a=b\n", pr["src/main/resources/application.properties"])
        self.assertIn("db.platform=org.hibernate.dialect.Oracle12cDialect", pr["src/main/resources/db.properties"])
        self.assertIn("H2Dialect", pr["src/main/resources/application-x.yml"])
        self.assertEqual(1, len(todo), todo)
        self.assertIn("custom OpenJPA dictionary", todo[0])
        self.assertEqual(4, len(changes), changes)
        self.assertEqual(([], []), sm.openjpa_database_platform(pr.root))

    def test_jpa_base_configuration(self):
        pr = self.project({"src/main/java/a/Cfg.java": """
            package a;
            import java.util.Map;
            import org.springframework.boot.autoconfigure.orm.jpa.JpaBaseConfiguration;
            @Configuration
            public class Cfg extends JpaBaseConfiguration {
                @Override
                protected Map<String, Object> getVendorProperties() {
                    return Map.of("a", "b");
                }
                @Override
                protected String[] getPackagesToScan() {
                    return new String[] {"a.x", "a.y"};
                }
            }
            """})
        changes, todo = sm.fix_jpa_base_configuration(pr.root)
        s = pr["src/main/java/a/Cfg.java"]
        self.assertIn("getVendorProperties(DataSource dataSource) {", s)
        self.assertIn("import javax.sql.DataSource;", s)
        self.assertIn('@EntityScan({"a.x", "a.y"})\npublic class Cfg', s)
        self.assertNotIn("getPackagesToScan", s)
        self.assertEqual((1, 0), (len(changes), len(todo)))
        self.assertEqual(([], []), sm.fix_jpa_base_configuration(pr.root))


class SaveIsMergeTest(unittest.TestCase):
    """repo.save(x) persists only new objects. For the others Spring Data calls merge(): the stored object is the one save()
    returns, later changes of x are stored by neither provider - the call must not move behind them."""
    ENTITY = ("package a;\nimport javax.persistence.*;\n@Entity\npublic class %s {\n    @Id %sprivate Long id;\n    %sprivate String name;\n"
              "    private Integer nr;\n    public Long getId() { return id; }\n    public void setId(Long i) { id = i; }\n"
              "    public void setName(String n) { name = n; }\n    public void setNr(Integer n) { nr = n; }\n}\n")

    def fix(self, body, head="@org.springframework.stereotype.Service\n@org.springframework.transaction.annotation.Transactional\n", extra=None):
        pr = Project({"src/main/java/a/Gen.java": self.ENTITY % ("Gen", "@GeneratedValue ", ""),
                      "src/main/java/a/Asg.java": self.ENTITY % ("Asg", "", ""),
                      "src/main/java/a/Ver.java": self.ENTITY % ("Ver", "", "@Version private Long ver;\n    "),
                      "src/main/java/a/Pri.java": self.ENTITY % ("Pri", "", "@Version private int ver;\n    "),
                      "src/main/java/a/Req.java": (self.ENTITY % ("Req", "", "")).replace("private String", "@Column(nullable = false) private String"),
                      "src/main/java/a/Per.java": (self.ENTITY % ("Per", "", "")).replace("class Per", "class Per implements Persistable<Long>"),
                      "src/main/java/a/Svc.java": "package a;\n" + head + "public class Svc {\n    private XRepository repo;\n" + body + "}\n",
                      **(extra or {})})
        self.addCleanup(pr.close)
        changes, todo = sm.fix_early_persists(pr.root)
        s = pr["src/main/java/a/Svc.java"]
        self.assertEqual([], sm.fix_early_persists(pr.root)[0])
        return s, changes, todo

    def moved(self, before, **kw):
        s, _, todo = self.fix(f"    void m(Long id) {{\n        {before}\n        repo.save(g);\n        g.setName(\"later\");\n    }}\n", **kw)
        return s.index("setName") < s.index("repo.save"), todo

    def test_new_objects_only(self):
        for before, expected in {
            "Gen g = new Gen();": True,
            "Gen g = new Gen(); g.setId(null);": True,
            "Gen g = new Gen(); g.setId(id);": False,                    # the id says: an existing row
            "Asg g = new Asg(); g.setId(1L);": False,                    # assigned id: always merge()
            "Ver g = new Ver(); g.setId(1L);": True,                     # no version yet: new
            "Pri g = new Pri(); g.setId(1L);": False,                    # an int version says nothing
            "Per g = new Per(); g.setId(1L);": True,                     # Persistable.isNew()
            "Gen g = repo.findById(id).get(); em.detach(g);": False,
            "Gen g = null; g = new Gen();": True,
            "Unknown g = new Unknown();": True,                          # not an entity of the project: as persist()
        }.items():
            got, todo = self.moved(before)
            self.assertEqual(expected, got, before)
            self.assertEqual([], todo, before)

    def test_outside_a_transaction_save_commits_at_once(self):
        ctl = "@org.springframework.web.bind.annotation.RestController\n"
        self.assertFalse(self.moved("Gen g = new Gen();", head=ctl)[0])
        self.assertTrue(self.moved("Gen g = new Gen();", head=ctl + "@Transactional\n")[0])
        self.assertTrue(self.moved("Gen g = new Gen();", head=ctl + "@CompanyController\n")[0])      # may start one
        self.assertTrue(self.moved("Gen g = new Gen();", head="@Service\n")[0])                      # nobody known calls it
        call = "package a;\n%s\npublic class Ctl {\n    void x(Svc s) { s.m(1L); }\n}\n"
        self.assertFalse(self.moved("Gen g = new Gen();", head="@Service\n", extra={"src/main/java/a/Ctl.java": call % "@RestController"})[0])
        self.assertTrue(self.moved("Gen g = new Gen();", head="@Service\n", extra={"src/main/java/a/Ctl.java": call % "@Transactional"})[0])
        xml = {"src/main/java/a/Ctl.java": call % "@RestController", "src/main/resources/ctx.xml": "<beans><tx:advice id=\"a\"/></beans>"}
        self.assertTrue(self.moved("Gen g = new Gen();", head="@Service\n", extra=xml)[0])
        tx = "Gen g = new Gen(); TransactionTemplate t = null; t.execute(null);"
        self.assertTrue(self.moved(tx, head=ctl)[0])

    def test_parameters_are_judged_by_the_callers(self):
        m = "    void %s(Gen g) {\n        repo.save(g);\n        g.setName(\"later\");\n    }\n"
        s, changes, todo = self.fix(m % "onlyNew" + m % "onlyLoaded" + m % "both" + m % "unknown" + """
    void calls(Long id) {
        onlyNew(new Gen());
        Gen x = make();
        onlyNew(x);
        Gen y = repo.findById(id).get();
        onlyLoaded(y);
        both(x);
        both(y);
    }
    private Gen make() {
        Gen g = new Gen();
        g.setNr(1);
        return g;
    }
""")
        body = {n: s[s.index(f"void {n}("):] for n in ("onlyNew", "onlyLoaded", "both", "unknown")}
        moved = {n: b.index("setName") < b.index("repo.save") for n, b in body.items()}
        self.assertEqual({"onlyNew": True, "onlyLoaded": False, "both": False, "unknown": True}, moved)
        self.assertEqual(1, len(todo), todo)
        self.assertIn("some callers pass a new object, others an existing row", todo[0])
        self.assertEqual([False, True], ["can also be an existing row" in c for c in changes])

    def test_the_result_of_save_is_filled(self):
        s, _, todo = self.fix("""
    void alias(String n) {
        Gen g = new Gen();
        Gen saved = repo.save(g);
        saved.setName(n);
        saved.setNr(3);
        log.info(saved.getId());
    }
    void merged(String n) {
        Asg g = new Asg();
        g.setId(3L);
        g = repo.save(g);
        g.setName(n);
    }
    void required(String n) {
        Req r = new Req();
        r.setId(3L);
        Req saved = repo.save(r);
        saved.setNr(4);
        saved.setName(n);
    }
""")
        self.assertIn("        g.setName(n);\n        g.setNr(3);\n        Gen saved = repo.save(g);\n        log.info(saved.getId());", s)
        self.assertIn("        g = repo.save(g);\n        g.setName(n);\n", s)                 # merge(): an UPDATE follows, n may be null
        self.assertIn("        r.setName(n);\n        Req saved = repo.save(r);\n        saved.setNr(4);\n", s)      # NOT NULL column
        self.assertEqual([], todo)

    def test_elements_of_save_all(self):
        s, _, _ = self.fix("""
    void all() {
        Gen a = new Gen();
        repo.saveAll(List.of(a));
        a.setName("x");
        Asg b = new Asg();
        b.setId(4L);
        repo.saveAll(List.of(b));
        b.setName("later");
    }
""")
        self.assertIn('a.setName("x");\n        repo.saveAll(List.of(a));', s)
        self.assertIn('repo.saveAll(List.of(b));\n        b.setName("later");', s)


class EarlyPersistTest(unittest.TestCase):
    SRC = """package a.svc;

class S {
    void simple() {
        Firma f = new Firma();
        firmaRepository.save(f);
        f.setName("x");   // fill
        f.setNr(1);
        log.info("done");
    }
    void guarded(Quelle q) {
        if (q.getId() == null) {
            quelleRepository.saveAndFlush(q);
        }
        q.setTyp("FB");
    }
    void idRead() {
        Firma f = new Firma();
        em.persist(f);
        Long id = f.getId();
        f.setName("y");
    }
    void viaMethod() {
        Firma f = new Firma();
        em.persist(f);
        befuelle(f);
    }
    void wired() {
        Un u = new Un();
        Vz v = new Vz();
        unRepository.save(u);
        v.setUnternehmen(u);
        vzRepository.save(v);
        u.setVollzug(v);
    }
    void collectionsOnly() {
        Un u = new Un();
        u.setName("n");
        em.persist(u);
        u.getKinder().add(k);
    }
    void all() {
        Firma a = new Firma();
        List<Firma> list = List.of(a);
        firmaRepository.saveAllAndFlush(list);
        a.setName("a");
    }
    void notJpa(Set<String> names) {
        cache.save(names);
        names.add("x");
    }
}
"""

    def test_moved_behind_the_filling_code(self):
        pr = Project({"src/main/java/a/svc/S.java": self.SRC})
        changes, todo = sm.fix_early_persists(pr.root)
        s = pr["src/main/java/a/svc/S.java"]
        self.assertIn('f.setName("x");   // fill\n        f.setNr(1);\n        firmaRepository.save(f);\n        log.info', s)
        self.assertIn('q.setTyp("FB");\n        if (q.getId() == null) {', s)                      # 'id early' guard moves as a whole
        self.assertIn("em.persist(f);\n        Long id = f.getId();", s)                           # id read in between: kept
        self.assertIn("v.setUnternehmen(u);\n        u.setVollzug(v);\n        unRepository.save(u);\n        vzRepository.save(v);", s)
        self.assertIn('u.setName("n");\n        em.persist(u);\n        u.getKinder().add(k);', s)  # collections: not an early persist
        self.assertIn('a.setName("a");\n        firmaRepository.saveAllAndFlush(list);', s)
        self.assertIn("cache.save(names);", s)
        self.assertEqual(len(changes), 4)
        self.assertTrue(any("S.java:19: early persist(f)" in x and "getId() is read" in x for x in todo))
        self.assertTrue(any("passed to befuelle()" in x for x in todo))
        self.assertEqual(sm.fix_early_persists(pr.root)[0], [])
        pr.close()

    def test_code_mode_hooks_nothing_into_hibernate(self):
        files = dict(OpenJpaSemanticsTest.FILES)
        files["core/src/main/java/at/x/core/model/Firma.java"] = ("package at.x.core.model;\n\n@Entity\n@Table(name = \"T_FIRMA\")\n"
                                                                 "public class Firma {\n  @Id Long id;\n}\n")
        files["web/src/main/java/at/x/web/S.java"] = ("package at.x.web;\nclass S {\n  void a() {\n    Firma f = new Firma();\n"
                                                     "    em.persist(f);\n    befuelle(f);\n  }\n  void b() {\n"
                                                     "    em.createNativeQuery(\"update T_FIRMA set X = 1\").executeUpdate();\n  }\n}\n")
        pr = Project(files)
        base = "core/src/main/java/at/x/core/model/hibernate/"
        svc = "core/src/main/resources/META-INF/services/org.hibernate.integrator.spi.Integrator"
        changes, todo = sm.fix_openjpa_semantics(pr.root, "3.5", compat="code")
        self.assertEqual([], list(pr.root.rglob("OpenJpa*.java")))
        self.assertNotIn("OpenJpa", pr[svc] if pr.exists(svc) else "")
        self.assertTrue(any("could not be rewritten automatically" in x and "--openjpa-compat listeners" in x for x in todo))
        self.assertIn("@DynamicUpdate\n@Entity", pr["core/src/main/java/at/x/core/model/Firma.java"])   # native update on T_FIRMA
        self.assertFalse(pr.exists("core/src/main/resources/hibernate.properties"))    # no cascading merge in the project
        sm.fix_openjpa_semantics(pr.root, "3.5", compat="listeners")                   # the emulation, on request
        self.assertTrue(pr.exists(base + "OpenJpaInsertStateListener.java"))
        self.assertIn("setDynamicUpdate(true)", pr[base + "OpenJpaSemanticsIntegrator.java"])
        self.assertIn("hibernate.check_nullability=false", pr["core/src/main/resources/hibernate.properties"])
        changes, _ = sm.fix_openjpa_semantics(pr.root, "3.5", compat="code")           # and away again
        self.assertEqual([], list(pr.root.rglob("OpenJpa*.java")))
        self.assertNotIn("OpenJpa", pr[svc] if pr.exists(svc) else "")
        self.assertFalse(pr.exists("core/src/main/resources/hibernate.properties"))
        self.assertEqual([], sm.fix_openjpa_semantics(pr.root, "3.5", compat="code")[0])
        pr.close()

    def test_called_methods_are_looked_into(self):
        src = """package a;
class S {
    void a(Un parent) {
        Un u = new Un();
        em.persist(u);
        fill(u);
    }
    void b(Un parent) {
        Un u = new Un();
        em.persist(u);
        show(u);
        client.send(u);
    }
    void c(String name) {
        Un u = new Un();
        em.persist(u);
        Long id = u.getId();
        u.setName(name);
        u.setNr(id);
    }
    void d() {
        Un u = new Un();
        em.persist(u);
        em.flush();
        u.setName("x");
    }
    void e() {
        Un u = new Un();
        em.persist(u);
        fillAndFind(u);
    }
    private void fill(Un x) {
        x.setName("n");
    }
    private void show(Un x) {
        log.info(x.getName());
    }
    private void fillAndFind(Un x) {
        em.createQuery("select x from X x").getResultList();
        x.setName("n");
    }
}
"""
        pr = Project({"src/main/java/a/S.java": src})
        changes, todo = sm.fix_early_persists(pr.root)
        s = pr["src/main/java/a/S.java"]
        self.assertIn("        fill(u);\n        em.persist(u);\n    }", s)
        self.assertIn("        em.persist(u);\n        show(u);\n", s)
        self.assertIn("        u.setName(name);\n        em.persist(u);\n        Long id = u.getId();\n        u.setNr(id);", s)
        self.assertIn("        em.persist(u);\n        em.flush();\n        u.setName(\"x\");", s)
        self.assertEqual(2, len(todo), todo)
        self.assertTrue(any("getId() is read" in x for x in todo) and any("fillAndFind" in x for x in todo), todo)
        self.assertEqual([], sm.fix_early_persists(pr.root)[0])
        pr.close()


class RedundantMergeTest(unittest.TestCase):
    MODEL = {
        "src/main/java/a/model/Unternehmen.java": "package a.model;\n@Entity\npublic class Unternehmen {\n"
            "    @OneToMany(mappedBy = \"u\", cascade = {CascadeType.MERGE, CascadeType.PERSIST}) List<ExtKey> extKeys;\n}\n",
        "src/main/java/a/model/ExtKey.java": "package a.model;\n@Entity\npublic class ExtKey { @Id @GeneratedValue Long id; @ManyToOne Unternehmen u; }\n",
        "src/main/java/a/model/Nur.java": "package a.model;\n@Entity\npublic class Nur { @OneToMany(cascade = CascadeType.MERGE) List<ExtKey> k; }\n",
    }
    SRC = """package a.svc;

@Service
public class S {
    @Transactional
    public void move(Long m, Long s) {
        Unternehmen master = unternehmenRepository.findById(m).orElseThrow();
        Unternehmen slave = unternehmenRepository.getById(s);
        for (ExtKey ek : slave.getExtKeys()) {
            ek.setU(master);
            unternehmenRepository.saveAndFlush(master);
        }
        unternehmenRepository.save(slave);
    }

    @Transactional
    public Unternehmen ret(Long id) {
        Unternehmen u = em.find(Unternehmen.class, id);
        return unternehmenRepository.save(u);
    }

    public void noTx(Long id) {
        Unternehmen u = unternehmenRepository.findById(id).get();
        unternehmenRepository.save(u);
    }

    @Transactional(readOnly = true)
    public void readOnly(Long id) {
        Unternehmen u = em.find(Unternehmen.class, id);
        em.merge(u);
    }

    @Transactional
    public void mergeNew() {
        ExtKey k = new ExtKey();
        em.merge(k);
        ExtKey known = new ExtKey();
        known.setId(5L);
        em.merge(known);
    }

    @Transactional
    public void mergeOnlyCascade(Long id) {
        Nur n = em.find(Nur.class, id);
        nurRepository.save(n);
    }

    @Transactional
    public void param(Unternehmen u) {
        for (ExtKey ek : u.getExtKeys()) {
            unternehmenRepository.save(u);
        }
    }
}
"""

    def test_loaded_entities_need_no_save(self):
        pr = Project({**self.MODEL, "src/main/java/a/svc/S.java": self.SRC})
        changes, todo = sm.fix_redundant_merges(pr.root)
        s = pr["src/main/java/a/svc/S.java"]
        self.assertIn("ek.setU(master);\n            unternehmenRepository.flush();\n        }\n    }", s)   # save(slave) gone too
        self.assertIn("return u;", s)
        self.assertIn("Unternehmen u = unternehmenRepository.findById(id).get();\n        unternehmenRepository.save(u);", s)  # no tx
        self.assertIn("em.merge(u);", s)                                                         # read-only tx
        self.assertIn("em.persist(k);", s)
        self.assertIn("em.merge(known);", s)                                                     # its id may exist: an update
        self.assertIn("nurRepository.save(n);", s)                                               # MERGE-only cascade
        self.assertIn("for (ExtKey ek : u.getExtKeys()) {\n            unternehmenRepository.save(u);", s)
        self.assertTrue(any("inside a loop over u.getExtKeys()" in x for x in todo))
        self.assertEqual(len(changes), 4)
        self.assertEqual(sm.fix_redundant_merges(pr.root)[0], [])
        pr.close()

    def test_entity_copies_only_with_cascading_merge(self):
        files = dict(OpenJpaSemanticsTest.FILES)
        files["core/src/main/java/at/x/core/model/Kind.java"] = "package at.x.core.model;\n@Entity\npublic class Kind { @ManyToOne(cascade = CascadeType.ALL) private Firma f; }\n"
        pr = Project(files)
        self.addCleanup(pr.close)
        sm.fix_openjpa_semantics(pr.root, "3.5", compat="code")
        self.assertIn("hibernate.event.merge.entity_copy_observer=allow", pr["core/src/main/resources/hibernate.properties"])


class OpenJpaLeftoversTest(unittest.TestCase):
    FILES = {
        "src/main/java/a/model/TypS.java": """package a.model;

import javax.persistence.*;

@Entity
public class TypS {
    @Id private Short ordId;
    @OneToMany(mappedBy = "t")
    private List<Kind> kinder;
    @OneToMany(mappedBy = "t")
    @OrderBy("nr")
    private List<Kind> sortiert;
    public final List<Kind> getKinder() { return kinder; }

    @Override
    public boolean equals(Object o) {
        if (o == null || getClass() != o.getClass()) return false;
        return ordId.equals(((TypS) o).ordId) && other.getClass() != null;
    }
}
""",
        "src/main/java/a/svc/S.java": """package a.svc;

class S {
    void a(EntityManager em, Long id) {
        TypS t = em.find(TypS.class, 10000L);
        TypS u = em.find(TypS.class, id);
        Kind k = t.getKinder().get(0);
        Kind l = t.getSortiert().get(0);
        if (JpaUtil.isHibernateJpaProvider(em)) {
            em.flush();
        } else {
            ((OpenJPAEntityManager) em).evictAll();
        }
        if (!JpaUtil.isHibernateJpaProvider(em)) {
            unschedule(x);
        }
    }
    <T> List<T> sortiere(List<T> list) {
        Set<T> set = new TreeSet<>(cmp);
        set.addAll(list);
        return new ArrayList<>(set);
    }
}
""",
        "src/test/java/a/svc/STest.java": """package a.svc;
class STest {
    void testMultipleResults() { assertThat(m).contains("but expected unique result"); }
    void testNix() { assertThat(m).contains("selected no result, but expected unique result"); }
    void testUnklar() { assertThat(m).contains("but expected unique result"); }
}
""",
        "src/main/resources/application.properties": "logging.level.openjpa.Runtime=error\n"
            "jpaPropertyMap.additional={hibernate.dialect=x|\\\n  hibernate.check_nullability=false\\\n"
            "  hibernate.ddl-auto=none|\\\n  org.hibernate.flushMode=COMMIT}\n",
    }

    def test_rewritten_the_hibernate_way(self):
        pr = Project(dict(self.FILES))
        changes, todo = sm.fix_openjpa_code_leftovers(pr.root)
        e = pr["src/main/java/a/model/TypS.java"]
        self.assertIn("Hibernate.getClass(this) != Hibernate.getClass(o)", e)
        self.assertIn("other.getClass() != null", e)                                 # other objects: untouched
        self.assertIn("import org.hibernate.Hibernate;", e)
        self.assertIn("public List<Kind> getKinder()", e)
        self.assertFalse(any("has final methods" in x for x in todo))
        self.assertIn("    @OrderBy\n    @OneToMany(mappedBy = \"t\")\n    private List<Kind> kinder;", e)
        self.assertEqual(e.count("@OrderBy"), 2)
        s = pr["src/main/java/a/svc/S.java"]
        self.assertIn("em.find(TypS.class, (short) 10000)", s)
        self.assertIn("em.find(TypS.class, id.shortValue())", s)                    # a Long variable: converted
        self.assertIn("Kind l = t.getSortiert().get(0);\n        em.flush();\n    }", s)       # both provider branches resolved
        self.assertNotIn("isHibernateJpaProvider", s)
        self.assertTrue(any("new TreeSet<>(cmp)" in x for x in todo))
        tt = pr["src/test/java/a/svc/STest.java"]
        self.assertIn('testMultipleResults() { assertThat(m).contains("did not return a unique result")', tt)
        self.assertIn('testNix() { assertThat(m).contains("found for query")', tt)
        self.assertIn('testUnklar() { assertThat(m).contains("but expected unique result")', tt)
        cfg = pr["src/main/resources/application.properties"]
        self.assertNotIn("openjpa", cfg)
        self.assertIn("hibernate.check_nullability=false|\\\n", cfg)
        self.assertEqual(sm.fix_openjpa_code_leftovers(pr.root)[0], [])
        pr.close()


class NativeScalarQueryTest(unittest.TestCase):
    SRC = """package a.svc;

import java.util.List;

class T {
  List<?> a() {
    return entityManager
        .createNativeQuery(
            \"\"\"
            SELECT VBOID_I FROM T WHERE OID = %s, (x)
            \"\"\".formatted(u.getId()),
            Long.class)
        .getResultList();
  }
  Object b() { return em.createNativeQuery("select * from X", Unternehmen.class); }
  Object c() { return this.getEm().createNativeQuery("select a, (b) from X where y = ',)'", java.lang.String.class); }
}
"""

    def test_hibernate56_and_back(self):
        pr = Project({"src/main/java/a/model/E.java": "package a.model;\n@Entity\nclass E {}\n", "src/main/java/a/svc/T.java": self.SRC})
        changes, _ = sm.fix_native_scalar_queries(pr.root, True)
        s = pr["src/main/java/a/svc/T.java"]
        self.assertIn("import a.model.hibernate.NativeQueries;", s)
        self.assertIn('NativeQueries.create(entityManager, \"\"\"', s)
        self.assertIn('.formatted(u.getId()), Long.class)\n        .getResultList();', s)
        self.assertIn('em.createNativeQuery("select * from X", Unternehmen.class)', s)            # entity class: untouched
        self.assertIn("NativeQueries.create(this.getEm(), \"select a, (b) from X where y = ',)'\", java.lang.String.class)", s)
        self.assertIn("setResultTransformer", pr["src/main/java/a/model/hibernate/NativeQueries.java"])
        self.assertEqual(sm.fix_native_scalar_queries(pr.root, True), ([], []))
        changes, _ = sm.fix_native_scalar_queries(pr.root, False)                               # Boot 3: Hibernate 6/7
        self.assertEqual(pr["src/main/java/a/svc/T.java"].replace("entityManager.createNativeQuery(", "entityManager\n        .createNativeQuery(\n            "), 
                         pr["src/main/java/a/svc/T.java"].replace("entityManager.createNativeQuery(", "entityManager\n        .createNativeQuery(\n            "))
        s = pr["src/main/java/a/svc/T.java"]
        self.assertNotIn("NativeQueries", s)
        self.assertIn('entityManager.createNativeQuery(\"\"\"', s)
        self.assertIn("package a.svc;\n\nimport java.util.List;", s)
        self.assertFalse(pr.exists("src/main/java/a/model/hibernate/NativeQueries.java"))
        pr.close()


class OrganizeImportsTest(unittest.TestCase):
    def test_qualified_names_become_imports(self):
        java = ("package a.b;\n\nimport java.util.List;\n\n/** see java.util.Map and org.x.Y */\npublic class C {\n"
                "    java.util.Map<String, java.util.List<org.hibernate.mapping.Property>> m;\n"
                "    String s = \"org.hibernate.Hibernate.isInitialized\";\n"
                "    Object v = org.hibernate.mapping.Value.class; java.lang.String t; a.b.D d;\n"
                "    org.other.Value clash; java.util.Map.Entry e; // java.util.Set stays\n}\n")
        out = sm.organize_imports(java)
        self.assertIn("import java.util.List;\nimport java.util.Map;\nimport org.hibernate.mapping.Property;\n"
                      "import org.hibernate.mapping.Value;\n", out)
        self.assertIn("    Map<String, List<Property>> m;", out)
        self.assertIn('"org.hibernate.Hibernate.isInitialized"', out)                # strings untouched
        self.assertIn("/** see java.util.Map and org.x.Y */", out)                   # comments untouched
        self.assertIn("Object v = Value.class; String t; a.b.D d;", out)             # java.lang.* and own package: no import
        self.assertIn("org.other.Value clash; Map.Entry e; // java.util.Set stays", out)   # name clash keeps the qualified name
        self.assertEqual(sm.organize_imports(out), out)


class OpenJpaRuntimeSettingsTest(unittest.TestCase):
    CONFIG = ("jpaPropertyMap.base={openjpa.FlushBeforeQueries=false\\\n"
              "  |openjpa.QueryCache=false|openjpa.jdbc.DBDictionary=a.b.Db2ExtendedDictionary(appendWithUr=true,appendForReadOnly=true,\\\n"
              "  correctDiscriminatorRelationBugNames=${openjpa.x})|openjpa.IgnoreChanges=true|openjpa.PostLoadOnMerge=true|openjpa.Log=${openjpa.Log}\\\n"
              "  |openjpa.ConnectionFactoryProperties=${openjpa.ConnectionFactoryProperties}|\\\n\\\n}\n")

    def test_parses_pipe_map(self):
        s = sm.parse_openjpa_settings(self.CONFIG)
        self.assertEqual(s["openjpa.FlushBeforeQueries"], "false")
        self.assertEqual(s["openjpa.IgnoreChanges"], "true")
        self.assertIn("appendWithUr=true,appendForReadOnly=true,correctDiscriminatorRelationBugNames=${openjpa.x})", s["openjpa.jdbc.DBDictionary"])
        self.assertNotIn("openjpa.x", s)                            # a ${...} reference is not a setting
        x = sm.parse_openjpa_settings('<property name="openjpa.IgnoreChanges" value="true"/> m.put("openjpa.Log", "SQL=TRACE");')
        self.assertEqual((x["openjpa.IgnoreChanges"], x["openjpa.Log"]), ("true", "SQL=TRACE"))

    def test_flush_mode_commit_and_legacy_keys(self):
        pr = Project({"src/main/resources/application.properties": self.CONFIG.replace("openjpa.", "openjpa.") +
                      "jpaPropertyMap.additional=\\\nhibernate.dialect=x.D|\\\nhibernate.ejb.interceptor=x.I|\\\n"
                      "hibernate.check_nullability=false\\\nhibernate.ddl-auto=none|\\\n  org.hibernate.flushMode=COMMIT\n",
                      "src/main/java/a/E.java": "package a;\n@Entity\npublic class E {\n  @PostLoad void init() {}\n}\n"})
        changes, todo = sm.fix_openjpa_query_flush(pr.root)
        self.assertIn("org.hibernate.flushMode=COMMIT", pr["src/main/resources/hibernate.properties"])
        self.assertTrue(any("PostLoadOnMerge" in t and "src/main/java/a/E.java" in t for t in todo))
        changes, todo = sm.fix_hibernate_legacy_settings(pr.root)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("hibernate.session_factory.interceptor=x.I|", props)
        self.assertNotIn("hibernate.ejb.interceptor", props)
        self.assertTrue(any("misses the `|`" in t and "check_nullability=false" in t for t in todo), todo)
        sm.fix_openjpa_leftover_config(pr.root)                    # adds the missing | ...
        changes, todo = sm.fix_hibernate_legacy_settings(pr.root)  # ... then the dead key is visible as an entry
        props = pr["src/main/resources/application.properties"]
        self.assertIn("hibernate.check_nullability=false|\\\nhibernate.hbm2ddl.auto=none|\\\n  org.hibernate.flushMode=COMMIT", props)
        self.assertFalse([t for t in todo if "BLOCKING" in t], todo)
        pr.close()

    def test_no_postload_no_note(self):
        pr = Project({"src/main/resources/application.properties": self.CONFIG,
                      "src/main/java/a/E.java": "package a;\n@Entity\npublic class E {}\n"})
        changes, todo = sm.fix_openjpa_query_flush(pr.root)
        self.assertFalse([t for t in todo if "PostLoadOnMerge" in t])
        pr.close()

    def test_pipe_map_translated_in_place(self):
        cfg = (self.CONFIG.replace("openjpa.QueryCache=false|", "openjpa.QueryCache=false|openjpa.jdbc.Schema=URV|openjpa.InverseManager=true|")
               + "openjpa.Log=DefaultLevel=WARN, SQL=TRACE\nopenjpa.ConnectionFactoryProperties=PrettyPrint=true\nopenjpa.x=1\n"
               + "other.map={a=1|openjpa.LockTimeout=3000|b=2}\n")
        pr = Project({"src/main/resources/application.properties": cfg,
                      "src/main/java/a/E.java": "package a;\n@Entity\npublic class E {}\n"})
        before = sm.original_openjpa_settings(pr.root)
        changes, todo = sm.openjpa_property_maps(pr.root)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("jpaPropertyMap.base={hibernate.default_schema=URV|\\\n}", props)          # its trailing | style kept
        self.assertIn("other.map={a=1|javax.persistence.lock.timeout=3000|b=2}", props)
        self.assertIn("# spring-migrate: removed openjpa.InverseManager=true from jpaPropertyMap.base: OpenJPA kept both sides", props)
        self.assertIn("# spring-migrate: removed openjpa.jdbc.DBDictionary=a.b.Db2ExtendedDictionary(appendWithUr=true", props)
        self.assertTrue(any("InverseManager" in t for t in todo) and any("Db2ExtendedDictionary" in t for t in todo), todo)
        self.assertFalse([t for t in todo if "FlushBeforeQueries" in t or "QueryCache" in t or "Log" in t], todo)
        self.assertEqual(sm.openjpa_property_maps(pr.root), ([], []))       # idempotent
        # the ${openjpa.Log} source keys are not read any more -> removed; SQL logging carried over
        changes, todo = sm.openjpa_config_properties(pr.root)
        props = pr["src/main/resources/application.properties"]
        self.assertNotIn("openjpa.Log", props)
        self.assertNotIn("ConnectionFactoryProperties", props)
        self.assertIn("logging.level.org.hibernate.SQL=DEBUG", props)
        self.assertNotIn("openjpa.x", props.replace("${openjpa.x}", ""))   # only fed the removed dictionary entry
        # the semantics captured before the translation still drive the flush mode
        changes, todo = sm.fix_openjpa_query_flush(pr.root, before)
        self.assertIn("org.hibernate.flushMode=COMMIT", pr["src/main/resources/hibernate.properties"])
        pr.close()

    def test_placeholder_source_key_kept(self):
        pr = Project({"src/main/resources/application.properties": "openjpa.Log=SQL=TRACE\n",
                      "src/main/java/a/LogCfg.java": "package a;\nclass LogCfg { @Value(\"${openjpa.Log}\") String l; }\n"})
        sm.openjpa_config_properties(pr.root)
        self.assertEqual(pr["src/main/resources/application.properties"], "openjpa.Log=SQL=TRACE\n")
        pr.close()

    def test_spring_xml_java_and_persistence_xml(self):
        pr = Project({
            "src/main/resources/jpa-context.xml":
                '<beans>\n  <property name="jpaProperties">\n    <props>\n      <prop key="openjpa.Log">SQL=TRACE</prop>\n'
                '      <prop key="openjpa.jdbc.Schema">URV</prop>\n      <prop key="openjpa.InverseManager">true</prop>\n'
                '      <prop key="hibernate.x">1</prop>\n    </props>\n  </property>\n</beans>\n',
            "src/main/java/a/JpaCfg.java":
                "package a;\nclass JpaCfg {\n  void f(java.util.Map<String, Object> m, java.util.Properties p) {\n"
                "    m.put(\"openjpa.Log\", \"DefaultLevel=WARN\");\n    p.setProperty(\"openjpa.jdbc.Schema\", \"URV\");\n"
                "    java.util.Map<String, String> x = java.util.Map.of(\"openjpa.Multithreaded\", \"true\", \"a\", \"b\");\n  }\n}\n",
            "src/main/resources/META-INF/persistence.xml":
                '<persistence><persistence-unit name="u">\n'
                '  <provider>org.apache.openjpa.persistence.PersistenceProviderImpl</provider>\n  <properties>\n'
                '    <property name="openjpa.Log"\n              value="SQL=TRACE"/>\n'
                "    <property value='buildSchema(ForeignKeys=true)' name='openjpa.jdbc.SynchronizeMappings'></property>\n"
                '    <property name="openjpa.InverseManager" value="true"/>\n'
                '  </properties>\n</persistence-unit></persistence>\n'})
        c1, t1 = sm.openjpa_property_maps(pr.root)
        xml = pr["src/main/resources/jpa-context.xml"]
        self.assertNotIn('"openjpa.Log"', xml)
        self.assertIn('<prop key="hibernate.default_schema">URV</prop>', xml)
        self.assertIn("<!-- spring-migrate: removed openjpa.InverseManager=true:", xml)
        self.assertIn('<prop key="hibernate.x">1</prop>', xml)
        c2, t2 = sm.cm_openjpa_code_props(pr.root)
        java = pr["src/main/java/a/JpaCfg.java"]
        self.assertNotIn("openjpa.Log", java)                                   # only steered OpenJPA: statement removed
        self.assertIn('p.setProperty("hibernate.default_schema", "URV");', java)
        self.assertIn('java.util.Map.of("openjpa.Multithreaded", "true", "a", "b")', java)   # not a plain put: left, reported
        self.assertTrue(any("not a plain put" in t for t in t2), t2)
        c3, t3 = sm.openjpa_persistence_xml(pr.root)
        px = pr["src/main/resources/META-INF/persistence.xml"]
        self.assertNotIn("openjpa.Log", px)
        self.assertIn('<property name="hibernate.hbm2ddl.auto" value="update"/>', px)
        self.assertIn("TODO(spring-migrate): OpenJPA openjpa.InverseManager=true", px)
        self.assertFalse([t for t in t3 if "non-standard layout" in t], t3)
        pr.close()

    def test_dead_ddl_auto(self):
        pr = Project({"src/main/resources/application.properties":
                          "spring.jpa.properties.hibernate.ddl-auto=none\nm={hibernate.ddl-auto=update|x=1}\n",
                      "src/main/resources/application-dev.properties": "spring.jpa.properties.hibernate.ddl-auto=create-drop\n"})
        sm.fix_hibernate_legacy_settings(pr.root)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("spring.jpa.properties.hibernate.hbm2ddl.auto=none", props)
        self.assertIn("m={x=1}", props)
        self.assertIn("# spring-migrate: removed hibernate.ddl-auto=update from m - not a Hibernate setting", props)
        dev = pr["src/main/resources/application-dev.properties"]
        self.assertIn("# spring.jpa.properties.hibernate.ddl-auto=create-drop", dev)      # never switched on
        pr.close()

    def test_isolation_on_boot_hikari(self):
        files = {"src/main/resources/application.properties": "spring.datasource.url=jdbc:db2://h/db\n"
                                                              "jpaPropertyMap.base={openjpa.jdbc.TransactionIsolation=read-uncommitted}\n",
                 "src/main/java/a/E.java": "package a;\n@Entity\npublic class E {}\n"}
        pr = Project(dict(files))
        changes, todo = sm.fix_openjpa_query_flush(pr.root)
        self.assertIn("spring.datasource.hikari.transaction-isolation=TRANSACTION_READ_UNCOMMITTED", pr["src/main/resources/application.properties"])
        self.assertFalse([t for t in todo if "TransactionIsolation" in t])
        pr.close()
        files["src/main/java/a/Ds.java"] = "package a;\nclass Ds {\n  @Bean public DataSource dataSource() { return null; }\n}\n"
        pr = Project(files)
        changes, todo = sm.fix_openjpa_query_flush(pr.root)
        self.assertNotIn("hikari", pr["src/main/resources/application.properties"])
        self.assertTrue(any("TransactionIsolation=read-uncommitted" in t for t in todo))
        pr.close()


class LombokEntityEqualsTest(unittest.TestCase):
    def test_getter_none_becomes_protected_only_where_equals_uses_it(self):
        pr = Project({
            "src/main/java/a/TypOenace.java": """
                package a;
                @Entity
                @Data
                @EqualsAndHashCode(callSuper = false)
                public class TypOenace extends Pojo {
                  @Column(name = AT_EL_ID)
                  @Getter(AccessLevel.NONE)
                  @Setter(AccessLevel.NONE)
                  private Integer elementId;

                  @Getter(AccessLevel.NONE)
                  @EqualsAndHashCode.Exclude
                  private String excluded;

                  @Getter(AccessLevel.NONE)
                  private static String CONSTANT = "x";

                  @Data
                  public static class TypOenacePk {
                    public boolean equals(Object o) { return true; }
                  }
                }
                """,
            "src/main/java/a/Dto.java": "package a;\n@Data\npublic class Dto { @Getter(AccessLevel.NONE) private String x; }\n",
            "src/main/java/a/Own.java": "package a;\n@Entity\n@Data\npublic class Own { @Getter(AccessLevel.NONE) private String x;\n"
                                        "  public boolean equals(Object o) { return o == this; } }\n"})
        changes, todo = sm.fix_lombok_entity_equals(pr.root)
        t = pr["src/main/java/a/TypOenace.java"]
        self.assertIn("@Getter(AccessLevel.PROTECTED)\n  @Setter(AccessLevel.NONE)\n  private Integer elementId;", t)
        self.assertIn("@Getter(AccessLevel.NONE)\n  @EqualsAndHashCode.Exclude", t)      # not part of equals
        self.assertIn("@Getter(AccessLevel.NONE)\n  private static String CONSTANT", t)
        self.assertIn("@Getter(AccessLevel.NONE)", pr["src/main/java/a/Dto.java"])       # not an entity
        self.assertIn("@Getter(AccessLevel.NONE)", pr["src/main/java/a/Own.java"])       # own equals
        self.assertEqual(len(changes), 1)
        self.assertEqual(sm.fix_lombok_entity_equals(pr.root), ([], []))
        pr.close()


class CatchupTest(unittest.TestCase):
    OPENJPA_DEP = "<dependency><groupId>org.apache.openjpa</groupId><artifactId>openjpa</artifactId></dependency>"

    def steps(self, files, bv, target="4.1"):
        pr = Project(files)
        try:
            return {s.key: s for s in sm.assess_progress(pr.root, target, bv, preview=False, latest_27="2.7.18")}
        finally:
            pr.close()

    def test_untouched_openjpa_project(self):
        s = self.steps({"pom.xml": pom(self.OPENJPA_DEP),
                        "src/main/java/a/E.java": "package a;\nimport javax.persistence.Entity;\n@Entity class E {}\n"}, "2.7.13")
        self.assertEqual([s[k].status for k in ("1-boot-2.7-latest", sm.OPENJPA_STAGE, "2-boot-3.5", "3-boot-4.0", "4-boot-4.1")],
                         ["missing", "missing", "missing", "missing", "missing"])
        self.assertIn("latest 2.7 is 2.7.18", s["1-boot-2.7-latest"].evidence[0])

    def test_partly_done_by_hand(self):
        hib = "<dependency><groupId>org.hibernate</groupId><artifactId>hibernate-core</artifactId></dependency>"
        s = self.steps({"pom.xml": pom(self.OPENJPA_DEP + hib).replace("2.7.13", "2.7.18"),
                        "src/main/java/a/E.java": "package a;\nimport jakarta.persistence.Entity;\n@Entity class E {}\n",
                        "src/main/java/a/F.java": "package a;\nimport javax.servlet.Filter;\nclass F {}\n"}, "2.7.18", target="3.5")
        self.assertEqual(s["1-boot-2.7-latest"].status, "done")
        self.assertEqual(s[sm.OPENJPA_STAGE].status, "partial")
        self.assertIn("Hibernate is configured", s[sm.OPENJPA_STAGE].evidence)
        self.assertEqual(s["2-boot-3.5"].status, "partial")                        # jakarta already used on Boot 2
        self.assertIn("src/main/java/a/E.java", " ".join(s["2-boot-3.5"].evidence))
        self.assertNotIn("3-boot-4.0", s)                                           # target 3.5

    def test_tool_todo_comments_are_not_leftovers(self):
        xml = ('<persistence><persistence-unit name="u"><provider>org.hibernate.jpa.HibernatePersistenceProvider</provider>\n'
               '<!-- TODO(spring-migrate): OpenJPA openjpa.DataCache=true : dropped -->\n</persistence-unit></persistence>\n')
        s = self.steps({"pom.xml": pom("").replace("2.7.13", "3.5.6"),
                        "src/main/resources/META-INF/persistence.xml": xml,
                        "src/main/java/a/hibernate/OpenJpaSemanticsIntegrator.java": "package a.hibernate;\n// " + sm.SEMANTICS_MARKER + "\n"},
                       "3.5.6", target="3.5")
        self.assertEqual(s[sm.OPENJPA_STAGE].status, "done")
        self.assertIn("1 TODO note(s)", " ".join(s[sm.OPENJPA_STAGE].evidence))
        self.assertEqual(s["2-boot-3.5"].status, "done")
        self.assertEqual(s["fixes"].status, "partial")                              # preview=False: not checked

    def test_no_openjpa_is_not_applicable(self):
        s = self.steps({"pom.xml": pom("")}, "2.7.18")
        self.assertEqual(s[sm.OPENJPA_STAGE].status, "n/a")

    def test_dialog(self):
        steps = [sm.ProgressStep("a", "A", "done"), sm.ProgressStep("b", "B", "partial"), sm.ProgressStep("c", "C", "n/a"),
                 sm.ProgressStep("d", "D", "missing")]
        answers = lambda *xs: (lambda it: lambda q: next(it))(iter(xs))
        self.assertEqual([s.key for s in sm.choose_steps(steps, None, inp=answers("", "y"))], ["b", "d"])   # Enter = all open
        self.assertEqual([s.key for s in sm.choose_steps(steps, None, inp=answers("1,3,4", "j"))], ["a", "d"])  # n/a skipped
        self.assertEqual(sm.choose_steps(steps, None, inp=answers("", "n")), [])                            # not confirmed
        self.assertEqual(sm.choose_steps(steps, None, inp=answers("q")), [])
        self.assertEqual([s.key for s in sm.choose_steps(steps, "open")], ["b", "d"])
        self.assertEqual([s.key for s in sm.choose_steps(steps, "all")], ["a", "b", "d"])
        self.assertEqual([s.key for s in sm.choose_steps(steps, "2")], ["b"])


class ProxyGetClassLookupTest(unittest.TestCase):
    def test_lookups_use_real_entity_class(self):
        pr = Project({
            "src/main/java/a/model/E.java": "package a.model;\n@Entity\npublic class E {}\n",
            "src/main/java/a/service/S.java": """
                package a.service;
                class S {
                  Object r(EntityManager em, Pojo pojo, Session s) {
                    Object a = em.find(pojo.getClass(), pojo.getId());
                    Object b = entityManager.getReference(pojo.getVollzug().getClass(), 1L);
                    Object c = em.find(this.getClass(), 1L);
                    Object d = cache.put(pojo.getClass(), pojo);
                    return s.byId(pojo.getClass()).load(1L);
                  }
                }
                """})
        changes, _ = sm.fix_proxy_getclass_lookups(pr.root)
        s = pr["src/main/java/a/service/S.java"]
        self.assertIn("em.find(EntityClasses.of(pojo), pojo.getId())", s)
        self.assertIn("entityManager.getReference(EntityClasses.of(pojo.getVollzug()), 1L)", s)
        self.assertIn("em.find(this.getClass(), 1L)", s)                    # this: already the real class
        self.assertIn("cache.put(pojo.getClass(), pojo)", s)                # not a JPA lookup
        self.assertIn("s.byId(EntityClasses.of(pojo))", s)
        self.assertIn("import a.model.hibernate.EntityClasses;", s)
        self.assertIn("return (Class<? extends T>) Hibernate.getClass(entity);", pr["src/main/java/a/model/hibernate/EntityClasses.java"])
        self.assertEqual(sm.fix_proxy_getclass_lookups(pr.root), ([], []))
        pr.close()


class ManagementGapTest(unittest.TestCase):
    POM = """<project>
  <dependencies>
    <dependency>
      <groupId>org.jvnet.jaxb2_commons</groupId>
      <artifactId>jaxb2-basics-runtime</artifactId>
    </dependency>
  </dependencies>
  <build><plugins><plugin>
    <groupId>com.sun.xml.ws</groupId><artifactId>jaxws-maven-plugin</artifactId>
    <dependencies>
      <dependency><groupId>org.jvnet.jaxb2_commons</groupId><artifactId>jaxb2-basics</artifactId></dependency>
    </dependencies>
  </plugin></plugins></build>
</project>
"""

    def test_missing_version_messages_are_parsed(self):
        m = sm._MISSING_RX.search("[ERROR]     'build.plugins.plugin[com.sun.xml.ws:jaxws-maven-plugin].dependencies.dependency.version' "
                                  "for org.jvnet.jaxb2_commons:jaxb2-basics:jar is missing. @ line 241, column 21")
        self.assertEqual(m.groups(), ("com.sun.xml.ws", "jaxws-maven-plugin", "org.jvnet.jaxb2_commons", "jaxb2-basics", "241"))
        m = sm._MISSING_RX.search("'dependencies.dependency.version' for net.sourceforge.plantuml:plantuml-mit:jar is missing. @ line 251, column 21")
        self.assertEqual(m.group(3, 4), ("net.sourceforge.plantuml", "plantuml-mit"))

    def test_pins_dependency_and_plugin_dependency(self):
        out = sm._pin_version(self.POM, "org.jvnet.jaxb2_commons", "jaxb2-basics-runtime", "1.11.1", None, 3)
        out = sm._pin_version(out, "org.jvnet.jaxb2_commons", "jaxb2-basics", "1.11.1", "jaxws-maven-plugin", None)
        self.assertIn("<artifactId>jaxb2-basics-runtime</artifactId>\n      <version>1.11.1</version>", out)
        self.assertIn("<artifactId>jaxb2-basics</artifactId><version>1.11.1</version>", out)

    def test_boot4_gaps_pin_previous_version_but_never_boot_modules(self):
        pr = Project({"pom.xml": """<project>
  <dependencies>
    <dependency>
      <groupId>org.springframework.retry</groupId>
      <artifactId>spring-retry</artifactId>
    </dependency>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-loader-tools</artifactId>
    </dependency>
    <dependency>
      <groupId>org.springframework.cloud</groupId>
      <artifactId>spring-cloud-contract-wiremock</artifactId>
    </dependency>
  </dependencies>
</project>
"""})
        pom_path = pr.root / "pom.xml"
        calls = []

        def fake_effective_pom(root, exe, extra, env, out):
            calls.append(1)
            if "<version>2.0.13</version>" in pom_path.read_text():
                return 0, ""
            return 1, (f"[ERROR]   The project a:app:1.0 ({pom_path}) has 2 errors\n"
                       "[ERROR]     'dependencies.dependency.version' for org.springframework.retry:spring-retry:jar is missing. @ line 5, column 17\n"
                       "[ERROR]     'dependencies.dependency.version' for org.springframework.boot:spring-boot-loader-tools:jar is missing. @ line 9, column 17\n"
                       "[ERROR]     'dependencies.dependency.version' for org.springframework.cloud:spring-cloud-contract-wiremock:jar is missing. @ line 13, column 17\n")
        before = {"deps": {("org.springframework.retry", "spring-retry"): "2.0.13",
                           ("org.springframework.cloud", "spring-cloud-contract-wiremock"): "4.3.4",
                           ("org.springframework.boot", "spring-boot-loader-tools"): "3.5.16"}, "plugin_deps": {}}
        orig = sm._effective_pom
        sm._effective_pom = fake_effective_pom
        try:
            changes, todo = sm.fill_management_gaps(pr.root, before, "mvn", [], {}, new_bom="Spring Boot 4.0",
                                                    old_bom="Spring Boot 3.5", target="Boot 4.0 / Spring Framework 7")
        finally:
            sm._effective_pom = orig
        pom = pr["pom.xml"]
        self.assertIn("<artifactId>spring-retry</artifactId>\n      <version>2.0.13</version>", pom)
        self.assertIn("<artifactId>spring-cloud-contract-wiremock</artifactId>\n      <version>5.", pom)   # 4.3.4 was built for Boot 3.5
        self.assertNotIn("3.5.16", pom)  # a Boot 3.5 module in a Boot 4 build would break the app
        self.assertTrue([x for x in changes if "pinned org.springframework.retry:spring-retry:2.0.13 - Spring Boot 4.0 no longer manages it" in x], changes)
        self.assertTrue([x for x in todo if "spring-boot-loader-tools does not exist in Spring Boot 4.0" in x], todo)
        self.assertTrue([x for x in todo if "org.springframework.core.retry" in x], todo)  # successor named
        self.assertEqual(len([x for x in todo if "spring-boot-loader-tools" in x]), 1, todo)
        pr.close()


class ParameterNamesTest(unittest.TestCase):
    ROOT = ("<project>\n  <groupId>t</groupId><artifactId>root</artifactId><version>1</version><packaging>pom</packaging>\n"
            "  <parent><groupId>at.company</groupId><artifactId>company-parent</artifactId><version>7</version></parent>\n"
            "  <properties>\n    <java.version>17</java.version>\n  </properties>\n</project>\n")
    APP = "<project>\n  <parent><groupId>t</groupId><artifactId>root</artifactId><version>1</version></parent>\n  <artifactId>app</artifactId>\n</project>\n"
    TOOL = "<project>\n  <groupId>t</groupId><artifactId>tool</artifactId><version>1</version>\n</project>\n"

    def run_fix(self, pr, compiler="3.14.1", conf=""):
        calls = []

        def fake_effective_pom(root, exe, extra, env, out):          # Maven's view: app inherits the root's properties
            calls.append(1)
            blocks = []
            for pom in sorted(root.rglob("pom.xml")):
                text = pom.read_text()
                if "<artifactId>root</artifactId></parent>" in text.replace("<version>1</version>", ""):
                    text += (root / "pom.xml").read_text()
                props = "".join(re.findall(r"<maven\.compiler\.parameters>[^<]*</maven\.compiler\.parameters>", text))
                packaging = "<packaging>pom</packaging>" if "<packaging>pom" in pom.read_text() else ""
                blocks.append(f"<project>{packaging}<properties>{props}</properties><build><sourceDirectory>{pom.parent}/src/main/java"
                              f"</sourceDirectory><plugins><plugin><artifactId>maven-compiler-plugin</artifactId><version>{compiler}"
                              f"</version>{conf}</plugin></plugins></build></project>")
            out.write_text("<projects>" + "".join(blocks) + "</projects>")
            return 0, ""
        orig = sm._effective_pom
        sm._effective_pom = fake_effective_pom
        try:
            return sm.fix_parameter_names(pr.root, "mvn", [], {}), calls
        finally:
            sm._effective_pom = orig

    def project(self, root_pom=None):
        return Project({"pom.xml": root_pom or self.ROOT, "app/pom.xml": self.APP, "tool/pom.xml": self.TOOL,
                        "app/src/main/java/a/App.java": "package a;\nclass App {}\n",
                        "tool/src/main/java/a/Tool.java": "package a;\nclass Tool {}\n"})

    def test_builds_without_the_flag_get_it_where_maven_inherits_it(self):
        pr = self.project()
        (changes, todo), _ = self.run_fix(pr)
        flag = "<maven.compiler.parameters>true</maven.compiler.parameters>"
        self.assertIn(f"<properties>\n    {flag}\n    <java.version>17</java.version>", pr["pom.xml"])
        self.assertIn(flag, pr["tool/pom.xml"])                    # not a child of the root POM
        self.assertNotIn(flag, pr["app/pom.xml"])                  # inherits it
        self.assertEqual(([c.split(":")[0] for c in changes], todo), (["pom.xml", "tool/pom.xml"], []))
        self.assertEqual(self.run_fix(pr)[0], ([], []))            # idempotent
        pr.close()

    def test_boot_parent_compiles_with_the_flag_already(self):
        pr = self.project(self.ROOT.replace("<groupId>at.company</groupId><artifactId>company-parent</artifactId><version>7</version>",
                                            "<groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId>"
                                            "<version>3.5.16</version>"))
        (pr.root / "tool/pom.xml").write_text(self.APP.replace("<artifactId>app</artifactId>", "<artifactId>tool</artifactId>"))
        (result, calls) = self.run_fix(pr)
        self.assertEqual((result, calls), (([], []), []))          # not even an effective POM
        pr.close()

    def test_compilers_that_cannot_take_the_flag_are_reported(self):
        pr = self.project()
        (changes, todo), _ = self.run_fix(pr, compiler="3.1")
        self.assertEqual(len(todo), 2, todo)
        self.assertIn("predates the `parameters` option", todo[0])
        pr.close()
        pr = self.project()
        (changes, todo), _ = self.run_fix(pr, conf="<configuration><parameters>false</parameters></configuration>")
        self.assertTrue(todo and all("switches `parameters` off" in x for x in todo), todo)
        pr.close()


class GeneratedIdMergeTest(unittest.TestCase):
    def test_new_entity_with_id_set_then_saved_is_reported(self):
        pr = Project({
            "src/main/java/a/Base.java": "package a;\nimport javax.persistence.*;\n@MappedSuperclass\npublic abstract class Base {\n"
                                         "    @Id @GeneratedValue private Long id;\n    public void setId(Long id) { this.id = id; }\n}\n",
            "src/main/java/a/Customer.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class Customer extends Base {\n"
                                             "    private String name;\n    public void setName(String n) { name = n; }\n"
                                             "    public static B builder() { return new B(); }\n}\n",
            "src/main/java/a/Order.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class Order {\n"
                                          "    @Id private Long id;\n    public void setId(Long id) { this.id = id; }\n}\n",
            "src/main/java/a/Item.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class Item {\n"
                                         "    @Id @GeneratedValue private Long id;\n    @Version private Long version;\n"
                                         "    public void setId(Long id) { this.id = id; }\n}\n",
            "src/main/java/a/Svc.java": """
                package a;
                public class Svc {
                    void a(CustomerRepository repo, Long id) {
                        Customer c = new Customer();
                        c.setId(id);
                        c.setName("x");
                        repo.save(c);
                    }
                    void b(CustomerRepository repo) { Customer c = new Customer(); c.setName("x"); repo.save(c); }
                    void c(OrderRepository repo, Long id) { Order o = new Order(); o.setId(id); repo.save(o); }
                    void d(ItemRepository repo, Long id) { Item i = new Item(); i.setId(id); repo.save(i); }
                    void e(javax.persistence.EntityManager em, Long id) { Item i = new Item(); i.setId(id); em.merge(i); }
                    void f(CustomerRepository repo, Long id) { Customer c = Customer.builder().id(id).name("x").build(); repo.saveAndFlush(c); }
                    void g(CustomerRepository repo) { Customer c = new Customer(); c.setId(null); repo.save(c); }
                }
                """})
        _, todo = sm.check_generated_id_merges(pr.root)
        lines = sorted(int(x.split(":")[1]) for x in todo)
        self.assertEqual(lines, [4, 12, 13], todo)  # a (save), e (merge despite @Version), f (builder + saveAndFlush)
        self.assertTrue(all("OptimisticLockException" in x for x in todo), todo)
        pr.close()


class OpenJpaDefaultNamesTest(unittest.TestCase):
    """OpenJPA's default tables/columns, checked against the schemas OpenJPA 3.2 and Hibernate 5.6/6.6 create."""
    TGT = "package a;\nimport javax.persistence.*;\n@Entity\npublic class Tgt {\n    @Id\n    @Column(name = \"TGT_KEY\")\n    private Long id;\n}\n"
    ADR = "package a;\nimport javax.persistence.*;\n@Embeddable\npublic class Adr {\n    private String street;\n%s}\n"

    def project(self, own, extra=None):
        return Project({"pom.xml": pom(), "src/main/java/a/Tgt.java": self.TGT, "src/main/java/a/Adr.java": self.ADR % "",
                        "src/main/java/a/Own.java": own, **(extra or {})})

    def test_collections_maps_and_secondary_tables(self):
        pr = self.project("""\
package a;

import java.util.*;
import javax.persistence.*;

@Entity
@Table(name = "T_OWN")
@SecondaryTable(name = "S_OWN")
public class Own {
    @Id
    private Long id;

    @ElementCollection
    private List<String> tags;

    @ElementCollection
    @Column(length = 30)
    private Set<String> codes;

    @ElementCollection
    @Column(name = "NAMED")
    private Set<String> named;

    @ElementCollection
    private List<Adr> adrs;

    @ElementCollection
    private Map<String, Integer> counts;

    @OneToMany
    private Map<String, Tgt> byKey;

    @OneToMany(mappedBy = "own")
    @MapKey(name = "id")
    private Map<Long, Tgt> mapped;

    @ManyToMany
    private List<Tgt> many;
}
""", {"src/main/resources/application.yml": "spring:\n  datasource:\n    url: jdbc:db2://h:50000/X\n"})
        changes, todo = sm.fix_openjpa_default_names(pr.root)
        s = pr["src/main/java/a/Own.java"]
        self.assertIn('    @ElementCollection\n    @Column(name = "element")\n    private List<String> tags;', s)
        self.assertIn('    @Column(name = "element", length = 30)\n    private Set<String> codes;', s)
        self.assertIn('    @Column(name = "NAMED")\n    private Set<String> named;', s)
        self.assertIn('    @ElementCollection\n    private List<Adr> adrs;', s)
        self.assertIn('    @ElementCollection\n    @MapKeyColumn(name = "\\"KEY\\"")\n    @Column(name = "\\"VALUE\\"")\n    private Map<String, Integer> counts;', s)
        self.assertIn('    @OneToMany\n    @MapKeyColumn(name = "\\"KEY\\"")\n    @JoinTable(name = "T_OWN_byKey", inverseJoinColumns = '
                      '@JoinColumn(name = "value_TGT_KEY"))\n    private Map<String, Tgt> byKey;', s)
        self.assertIn('    @MapKey(name = "id")\n    private Map<Long, Tgt> mapped;', s)
        self.assertIn('    @ManyToMany\n    private List<Tgt> many;', s)
        self.assertIn('@SecondaryTable(name = "S_OWN", pkJoinColumns = @PrimaryKeyJoinColumn(name = "Own_id"))', s)
        self.assertEqual(todo, [])
        self.assertIn("physical-strategy: org.hibernate.boot.model.naming.PhysicalNamingStrategyStandardImpl",
                      pr["src/main/resources/application.yml"])               # was only done for application.properties
        (pr.root / "src/main/java/a/New.java").write_text(s.replace("class Own", "class New").replace('    @Column(name = "element")\n', ""))
        self.assertEqual(sm.fix_openjpa_default_names(pr.root), ([], []))     # once: later mappings are written for Hibernate
        pr.close()

    def test_custom_mapping_defaults_shared_join_table_and_embeddable(self):
        own = ("package a;\nimport java.util.*;\nimport javax.persistence.*;\n@Entity\npublic class Own {\n    @Id\n    private Long id;\n\n"
               "    @ManyToMany\n    private List<Tgt> one;\n\n    @OneToMany\n    private List<Tgt> two;\n}\n")
        adr = self.ADR % "\n    @ElementCollection\n    private java.util.List<String> lines;\n"
        pr = self.project(own, {"src/main/java/a/Adr.java": adr})
        _, todo = sm.cm_openjpa_default_names(pr.root)
        self.assertEqual(len(todo), 2, todo)
        self.assertTrue(any("one, two of Own share the join table Own_Tgt" in x for x in todo), todo)
        self.assertTrue(any("lines in the embeddable Adr" in x for x in todo), todo)
        pr.close()

    def test_table_generator_defaults_and_id_blocks(self):
        gen = ("package a;\nimport javax.persistence.*;\n@Entity\npublic class Own {\n    @Id\n    @GeneratedValue(strategy = GenerationType.TABLE, generator = \"g\")\n"
               "    @TableGenerator(%s)\n    private Long id;\n}\n")
        pr = self.project(gen % 'name = "g", table = "GEN"')
        sm.cm_openjpa_default_names(pr.root)
        self.assertIn('@TableGenerator(name = "g", table = "GEN", pkColumnName = "ID", valueColumnName = "SEQUENCE_VALUE", pkColumnValue = "DEFAULT")',
                      pr["src/main/java/a/Own.java"])
        changes, _ = sm.fix_openjpa_id_blocks(pr.root)
        self.assertEqual(len(changes), 1, changes)
        self.assertIn("\nhibernate.id.optimizer.pooled.preferred=pooled-lo\n", pr["src/main/resources/hibernate.properties"])
        self.assertEqual(sm.fix_openjpa_id_blocks(pr.root), ([], []))
        pr.close()
        pr = self.project(gen % 'name = "g", allocationSize = 1')           # no blocks: nothing to align
        self.assertEqual(sm.fix_openjpa_id_blocks(pr.root), ([], []))
        pr.close()
        pr = self.project(gen % 'name = "g"', {"src/main/resources/application.yml":
                          "spring:\n  jpa:\n    properties:\n      hibernate.id.optimizer.pooled.preferred: pooled\n"})
        self.assertEqual(sm.fix_openjpa_id_blocks(pr.root), ([], []))        # the project decides itself
        pr.close()

    def test_persistent_annotations_by_type(self):
        pr = self.project("""\
package a;

import java.util.*;
import javax.persistence.*;
import org.apache.openjpa.persistence.*;

@Entity
public class Own {
    @Id
    private Long id;

    @Persistent
    private Tgt plain;

    @Persistent(cascade = CascadeType.ALL, optional = false)
    private Tgt casc;

    @Persistent(mappedBy = "own")
    private Tgt back;

    @Persistent(embedded = true)
    private Adr adr;

    @Persistent(optional = false)
    private String text;

    @Persistent
    private List<String> odd;

    @PersistentCollection
    private List<String> tags;

    @PersistentCollection(elementCascade = CascadeType.PERSIST)
    private List<Tgt> join;

    @PersistentCollection(mappedBy = "own", fetch = FetchType.EAGER)
    private List<Tgt> children;

    @PersistentMap
    private Map<String, Tgt> byKey;
}
""")
        _, todo = sm.cm_openjpa_annotations(pr.root)
        s = pr["src/main/java/a/Own.java"]
        for x in ("@ManyToOne\n    private Tgt plain;", "@ManyToOne(optional = false, cascade = CascadeType.ALL)\n    private Tgt casc;",
                  '@OneToOne(mappedBy = "own")\n    private Tgt back;', "@Embedded\n    private Adr adr;", "@Basic(optional = false)\n    private String text;",
                  "@ElementCollection\n    private List<String> tags;", "@ManyToMany(cascade = CascadeType.PERSIST)\n    private List<Tgt> join;",
                  '@OneToMany(mappedBy = "own", fetch = FetchType.EAGER)\n    private List<Tgt> children;', "@ManyToMany\n    private Map<String, Tgt> byKey;"):
            self.assertIn("    " + x, s)
        self.assertNotIn("openjpa", s)
        self.assertEqual(len(todo), 1, todo)
        self.assertIn("odd (List<String>)", todo[0])
        pr.close()


class Hibernate5StorageTest(unittest.TestCase):
    ENTITY = ("package a;\nimport javax.persistence.*;\nimport java.time.*;\n@Entity\npublic class Ev {\n"
              "    private static final Boolean DEFAULT = true;\n    @Id private Long id;\n    @Column(nullable = false)\n"
              "    private boolean active;\n    private Instant createdAt;\n    OffsetDateTime seenAt;\n"
              "    @Transient private ZonedDateTime cached;\n}\n")
    DOC = ("package a;\nimport javax.persistence.*;\n@Embeddable\npublic class Doc {\n    private java.time.Duration took;\n"
           "    private Byte [] raw;\n    public Byte[] raw() { Byte[] copy = raw; return copy; }\n}\n")

    def project(self, files, migrate=True):
        pr = Project(files)
        import subprocess
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=pr.root, capture_output=True)
        g("init", "-q"); g("add", "-A"); g("commit", "-qm", "base")
        if migrate:                                   # the working tree is on Boot 3 now, the base commit on javax
            for p in pr.root.rglob("*.java"):
                p.write_text(p.read_text(encoding="utf-8").replace("javax.persistence", "jakarta.persistence"), encoding="utf-8")
        return pr

    def test_db2_project_keeps_hibernate5_storage(self):
        pr = self.project({"pom.xml": pom("<dependency><groupId>com.ibm.db2</groupId><artifactId>jcc</artifactId></dependency>"),
                           "src/main/java/a/Ev.java": self.ENTITY, "src/main/java/a/Doc.java": self.DOC,
                           "src/main/resources/application.properties": "spring.datasource.url=jdbc:db2://db:50000/APP\n",
                           "src/test/resources/hibernate.properties": "hibernate.show_sql=true\n",
                           "src/test/resources/schema.sql": "create table ev (id bigint, active boolean not null); -- H2\n"})
        changes, todo = sm.fix_hibernate5_storage(pr.root)
        hp = pr["src/main/resources/hibernate.properties"]
        self.assertIn("\nhibernate.type.preferred_boolean_jdbc_type=SMALLINT\n", hp)
        self.assertIn("\nhibernate.type.preferred_instant_jdbc_type=TIMESTAMP\n", hp)
        self.assertIn("\nhibernate.timezone.default_storage=NORMALIZE\n", hp)
        self.assertIn("\nhibernate.type.preferred_duration_jdbc_type=BIGINT\n", hp)
        self.assertIn("\nhibernate.type.wrapper_array_handling=LEGACY\n", hp)
        self.assertTrue(hp.startswith("# spring-migrate: booleans stay SMALLINT"), hp)
        self.assertIn("hibernate.type.preferred_instant_jdbc_type=TIMESTAMP", pr["src/test/resources/hibernate.properties"])
        self.assertEqual(len(changes), 6, changes)
        self.assertEqual(len(todo), 1, todo)          # the BOOLEAN column of the test schema
        self.assertIn("src/test/resources/schema.sql", todo[0])
        self.assertEqual(sm.fix_hibernate5_storage(pr.root), ([], []))       # idempotent
        # removed by hand after spring-migrate added it: stays removed
        (pr.root / "src/main/resources/hibernate.properties").write_text(hp.replace("hibernate.timezone.default_storage=NORMALIZE\n", ""))
        self.assertEqual(sm.fix_hibernate5_storage(pr.root), ([], []))
        pr.close()

    def test_only_what_the_project_needs(self):
        pr = self.project({"pom.xml": pom("<dependency><groupId>org.postgresql</groupId><artifactId>postgresql</artifactId></dependency>"),
                           "src/main/java/a/Ev.java": self.ENTITY, "src/main/java/a/Doc.java": self.DOC,
                           "src/main/resources/application.yml": "spring:\n  jpa:\n    properties:\n      hibernate:\n"
                                                                 "        timezone:\n          default_storage: NORMALIZE_UTC\n"})
        changes, todo = sm.fix_hibernate5_storage(pr.root)
        hp = pr["src/main/resources/hibernate.properties"]
        self.assertIn("hibernate.type.preferred_instant_jdbc_type=TIMESTAMP", hp)
        self.assertNotIn("preferred_boolean_jdbc_type", hp)                  # not DB2: booleans are the same in 5 and 6
        self.assertNotIn("default_storage", hp)                              # the project configures it itself
        self.assertIn("hibernate.type.wrapper_array_handling=LEGACY", hp)
        self.assertEqual((len(changes), todo), (3, []), changes)      # Instant, Duration, Byte[]
        pr.close()

    def test_db2_boolean_ddl_and_projects_already_on_jakarta(self):
        files = {"pom.xml": pom(), "src/main/java/a/Ev.java": self.ENTITY.replace("    private Instant createdAt;\n    OffsetDateTime seenAt;\n", ""),
                 "src/main/resources/application.properties": "spring.jpa.database-platform=org.hibernate.dialect.DB2Dialect\n",
                 "src/main/resources/db/migration/V2__flag.sql": "alter table ev add column archived boolean default false;\n"}
        pr = self.project(files)
        changes, todo = sm.fix_hibernate5_storage(pr.root)
        self.assertEqual(changes, [])
        self.assertTrue(todo and "V2__flag.sql" in todo[0] and "Ev.active" in todo[0], todo)
        self.assertFalse(pr.exists("src/main/resources/hibernate.properties"))
        pr.close()
        # the scripts show each boolean attribute's column: decided per attribute
        ddl = "create table ev (id bigint not null, active {0} not null, primary key (id));\n"
        sql = "src/main/resources/db/migration/V1__base.sql"
        pr = self.project({**files, sql: ddl.format("smallint")})            # only a column no entity maps is BOOLEAN
        changes, todo = sm.fix_hibernate5_storage(pr.root)
        self.assertEqual(todo, [])
        self.assertIn("preferred_boolean_jdbc_type=SMALLINT", pr["src/main/resources/hibernate.properties"])
        self.assertNotIn("JdbcTypeCode", pr["src/main/java/a/Ev.java"])
        pr.close()
        pr = self.project({**files, sql: ddl.format("boolean")})             # all BOOLEAN: Hibernate 6's default
        self.assertEqual(sm.fix_hibernate5_storage(pr.root), ([], []))
        pr.close()
        other = "package a;\nimport javax.persistence.*;\n@Entity\n@Table(name = \"T_OTHER\")\npublic class Other {\n    @Id\n    private Long id;\n\n" \
                "    @Column(name = \"FLG\")\n    private Boolean flag;\n}\n"
        pr = self.project({**files, sql: ddl.format("smallint") + "create table app.t_other (id bigint, flg boolean);\n",
                           "src/main/java/a/Other.java": other})             # mixed
        changes, todo = sm.fix_hibernate5_storage(pr.root)
        self.assertEqual(todo, [])
        self.assertIn("preferred_boolean_jdbc_type=SMALLINT", pr["src/main/resources/hibernate.properties"])
        self.assertIn('    @JdbcTypeCode(SqlTypes.BOOLEAN)\n    @Column(name = "FLG")\n    private Boolean flag;', pr["src/main/java/a/Other.java"])
        self.assertIn("import org.hibernate.type.SqlTypes;", pr["src/main/java/a/Other.java"])
        self.assertNotIn("JdbcTypeCode", pr["src/main/java/a/Ev.java"])
        self.assertEqual(sm.fix_hibernate5_storage(pr.root), ([], []))
        pr.close()
        files["src/main/java/a/Ev.java"] = self.ENTITY.replace("javax.persistence", "jakarta.persistence")
        del files["src/main/resources/db/migration/V2__flag.sql"]
        pr = self.project(files, migrate=False)       # ran on Hibernate 6 before: its data is stored the Hibernate 6 way
        self.assertEqual(sm.fix_hibernate5_storage(pr.root), ([], []))
        pr.close()


class SecurityDispatchTypesTest(unittest.TestCase):
    BASE = ("package a;\nimport org.springframework.security.config.annotation.web.configuration.WebSecurityConfigurerAdapter;\n"
            "public class Sec extends WebSecurityConfigurerAdapter {}\n")
    A = """
        package a;

        import org.springframework.context.annotation.Bean;
        import org.springframework.security.config.Customizer;
        import org.springframework.security.web.SecurityFilterChain;

        public class Sec {
            @Bean
            SecurityFilterChain chain(HttpSecurity http) throws Exception {
                http.csrf(csrf -> csrf.disable())
                    .authorizeHttpRequests(requests -> requests
                        .requestMatchers("/public/**").permitAll()
                        .anyRequest().authenticated())
                    .httpBasic(Customizer.withDefaults());
                return http.build();
            }
        }
        """
    B = """
        package a;

        public class Other {
            void one(HttpSecurity http) throws Exception {
                http.authorizeHttpRequests(authorize -> authorize.anyRequest().authenticated());
            }
            void two(HttpSecurity http) throws Exception {
                http.authorizeHttpRequests(a -> {
                    a.requestMatchers("/x").permitAll();
                    a.anyRequest().authenticated();
                });
            }
            void three(HttpSecurity http) throws Exception {
                http.authorizeHttpRequests()
                    .requestMatchers("/a").permitAll()
                    .anyRequest().authenticated();
            }
            void four(HttpSecurity http) throws Exception {
                http.authorizeHttpRequests(this::rules);
            }
        }
        """

    def project(self, base_text):
        pr = Project({"src/main/java/a/Sec.java": base_text})
        import subprocess
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=pr.root, capture_output=True)
        g("init", "-q"); g("add", "-A"); g("commit", "-qm", "base")
        for name, text in (("Sec", self.A), ("Other", self.B)):     # the migrated code
            (pr.root / f"src/main/java/a/{name}.java").write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        return pr

    def test_security5_projects_keep_unchecked_error_and_forward_dispatches(self):
        pr = self.project(self.BASE)
        changes, todo = sm.fix_security_dispatch_types(pr.root)
        permit = ".dispatcherTypeMatchers(DispatcherType.FORWARD, DispatcherType.ERROR).permitAll()"
        self.assertIn("import jakarta.servlet.DispatcherType;\nimport org.springframework.context.annotation.Bean;", pr["src/main/java/a/Sec.java"])
        self.assertIn(f".authorizeHttpRequests(requests -> requests\n                {permit}\n"
                      f"                .requestMatchers(\"/public/**\").permitAll()", pr["src/main/java/a/Sec.java"])
        other = pr["src/main/java/a/Other.java"]
        self.assertIn(f"http.authorizeHttpRequests(authorize -> authorize{permit}.anyRequest().authenticated());", other)
        self.assertIn(f"http.authorizeHttpRequests(a -> {{\n            a{permit};\n            a.requestMatchers(\"/x\")", other)
        self.assertIn(f"http.authorizeHttpRequests()\n            {permit}\n            .requestMatchers(\"/a\")", other)
        self.assertIn("http.authorizeHttpRequests(this::rules);", other)
        self.assertTrue(other.startswith("package a;\n\nimport jakarta.servlet.DispatcherType;\n"), other)
        self.assertEqual(len(changes), 2, changes)
        self.assertEqual(len(todo), 1, todo)
        self.assertIn("src/main/java/a/Other.java:19:", todo[0])                      # this::rules - the original line
        self.assertEqual(sm.fix_security_dispatch_types(pr.root), ([], []))           # idempotent
        sec = pr["src/main/java/a/Sec.java"]                                           # removed by hand: stays removed
        (pr.root / "src/main/java/a/Sec.java").write_text(sec.replace(f"                {permit}\n", ""), encoding="utf-8")
        self.assertEqual(sm.fix_security_dispatch_types(pr.root)[0], [])
        pr.close()

    def test_projects_already_on_security6_are_left_alone(self):
        pr = self.project("package a;\npublic class Sec {}\n")
        self.assertEqual(sm.fix_security_dispatch_types(pr.root), ([], []))
        pr.close()

    def test_cookie_csrf_repository_keeps_security5_token_handling(self):
        pr = self.project(self.BASE)
        sec = textwrap.dedent("""
            package a;

            import org.springframework.security.web.csrf.CookieCsrfTokenRepository;

            public class Sec {
                SecurityFilterChain chain(HttpSecurity http) throws Exception {
                    http.csrf(csrf -> csrf
                            .csrfTokenRepository(CookieCsrfTokenRepository.withHttpOnlyFalse())
                            .ignoringRequestMatchers("/hooks/**"))
                        .httpBasic(Customizer.withDefaults());
                    return http.build();
                }

                SecurityFilterChain api(HttpSecurity http) throws Exception {
                    return http.csrf(c -> c.csrfTokenRepository(CookieCsrfTokenRepository.withHttpOnlyFalse())).build();
                }
            }
            """).lstrip("\n")
        (pr.root / "src/main/java/a/Sec.java").write_text(sec, encoding="utf-8")
        changes, todo = sm.fix_security_csrf_cookie(pr.root)
        out = pr["src/main/java/a/Sec.java"]
        self.assertIn("                .csrfTokenRepository(CookieCsrfTokenRepository.withHttpOnlyFalse())\n"
                      "                .csrfTokenRequestHandler(security5CsrfTokenHandler())\n"
                      "                .ignoringRequestMatchers(\"/hooks/**\"))", out)
        self.assertIn("c.csrfTokenRepository(CookieCsrfTokenRepository.withHttpOnlyFalse()).csrfTokenRequestHandler(security5CsrfTokenHandler())).build();", out)
        self.assertIn("import org.springframework.security.web.csrf.CsrfTokenRequestAttributeHandler;", out)
        self.assertIn("        handler.setCsrfRequestAttributeName(null);\n        return handler;\n    }\n}\n", out)
        self.assertEqual(out.count("private static CsrfTokenRequestAttributeHandler security5CsrfTokenHandler()"), 1)
        self.assertEqual((len(changes), todo), (1, []))
        self.assertEqual(sm.fix_security_csrf_cookie(pr.root), ([], []))      # idempotent
        removed = out.replace("\n                .csrfTokenRequestHandler(security5CsrfTokenHandler())", "")
        removed = removed[:removed.index("\n    /**")] + "\n}\n"                  # handler and method removed by hand
        (pr.root / "src/main/java/a/Sec.java").write_text(removed, encoding="utf-8")
        self.assertEqual(sm.fix_security_csrf_cookie(pr.root), ([], []))      # stays removed
        pr.close()


class SecurityContextSaveTest(unittest.TestCase):
    SEC = """
        package a;

        public class Sec {
            @Bean
            @Order(2)
            public SecurityFilterChain web(HttpSecurity http) throws Exception {

                http.csrf(csrf -> csrf.disable())
                    .authorizeHttpRequests(requests -> requests.anyRequest().authenticated());
                return http.build();
            }

            @Bean
            @Order(1)
            SecurityFilterChain api(HttpSecurity http) throws Exception {
                http.securityMatcher("/api/**")
                    .sessionManagement(s -> s.sessionCreationPolicy(SessionCreationPolicy.STATELESS));
                return http.build();
            }

            @Bean
            DefaultSecurityFilterChain admin(final HttpSecurity httpSecurity, JwtDecoder decoder) throws Exception { return httpSecurity.build(); }
        }
        """
    LOGIN = """
        package a;

        @RestController
        public class LoginController {
            @PostMapping("/login")
            public void login(@RequestParam String user) {
                SecurityContextHolder.getContext().setAuthentication(new UsernamePasswordAuthenticationToken(user, null, List.of()));
            }
        }
        """

    def project(self, files, base=SecurityDispatchTypesTest.BASE):
        pr = Project({"src/main/java/a/Sec.java": base})
        import subprocess
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=pr.root, capture_output=True)
        g("init", "-q"); g("add", "-A"); g("commit", "-qm", "base")
        for name, text in {"Sec": self.SEC, **files}.items():          # the migrated code
            (pr.root / f"src/main/java/a/{name}.java").write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        return pr

    def test_logins_made_in_code_stay_in_the_session(self):
        pr = self.project({"LoginController": self.LOGIN})
        changes, todo = sm.fix_security_context_save(pr.root)
        sec = pr["src/main/java/a/Sec.java"]
        save = "securityContext(securityContext -> securityContext.requireExplicitSave(false));"
        self.assertIn("    public SecurityFilterChain web(HttpSecurity http) throws Exception {\n\n"
                      "        // spring-migrate: logins made in code (LoginController) stay in the session, as with Spring Security 5\n"
                      f"        http.{save}\n        http.csrf(csrf -> csrf.disable())", sec)
        self.assertIn("SecurityFilterChain api(HttpSecurity http) throws Exception {\n        http.securityMatcher", sec)  # STATELESS
        self.assertIn(f"JwtDecoder decoder) throws Exception {{ httpSecurity.{save} return httpSecurity.build(); }}", sec)
        self.assertEqual(sec.count(save), 2)
        self.assertEqual((len(changes), todo), (1, []))
        self.assertIn("src/main/java/a/LoginController.java", changes[0])
        self.assertEqual(sm.fix_security_context_save(pr.root), ([], []))     # idempotent
        removed = "".join(line for line in sec.splitlines(True) if "spring-migrate" not in line and save not in line)
        (pr.root / "src/main/java/a/Sec.java").write_text(removed, encoding="utf-8")
        self.assertEqual(sm.fix_security_context_save(pr.root), ([], []))     # removed by hand: stays removed
        pr.close()

    def test_custom_login_filters_count_unless_they_save_the_login_themselves(self):
        filt = """
            package a;
            public class JsonLoginFilter extends AbstractAuthenticationProcessingFilter {
                public JsonLoginFilter() { super("/api/login"); }
            }
            """
        pr = self.project({"JsonLoginFilter": filt})
        changes, _ = sm.fix_security_context_save(pr.root)
        self.assertEqual(len(changes), 1, changes)
        self.assertIn("logins made in code (JsonLoginFilter)", pr["src/main/java/a/Sec.java"])
        pr.close()
        pr = self.project({"JsonLoginFilter": filt.replace('super("/api/login"); }',
                                                           'super("/api/login"); setSecurityContextRepository(repo); }')})
        self.assertEqual(sm.fix_security_context_save(pr.root), ([], []))
        pr.close()

    def test_per_request_authentication_and_jobs_need_no_session(self):
        files = {
            "JwtFilter": """
                package a;
                public class JwtFilter extends OncePerRequestFilter {
                    protected void doFilterInternal(HttpServletRequest req, HttpServletResponse res, FilterChain chain) {
                        SecurityContextHolder.getContext().setAuthentication(parse(req));
                    }
                }
                """,
            "Job": """
                package a;
                public class Job {
                    @Scheduled(fixedDelay = 1000)
                    void run() { SecurityContextHolder.getContext().setAuthentication(SYSTEM); }
                }
                """,
            "Logout": """
                package a;
                @RestController
                public class Logout {
                    @PostMapping("/bye") void bye() { SecurityContextHolder.getContext().setAuthentication(null); }
                }
                """,
            "Propagate": """
                package a;
                public class Propagate implements TaskDecorator {
                    public Runnable decorate(Runnable r) {
                        SecurityContext ctx = SecurityContextHolder.getContext();
                        return () -> { SecurityContextHolder.setContext(ctx); r.run(); };
                    }
                }
                """}
        pr = self.project(files)
        self.assertEqual(sm.fix_security_context_save(pr.root), ([], []))
        pr.close()
        pr = self.project({"LoginController": self.LOGIN}, base="package a;\npublic class Sec {}\n")   # Security 6 rules
        self.assertEqual(sm.fix_security_context_save(pr.root), ([], []))
        pr.close()


class UndertowTest(unittest.TestCase):
    def test_undertow_to_tomcat_maven(self):
        pr = Project({
            "pom.xml": pom("""<dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-web</artifactId>
      <exclusions>
        <exclusion>
          <groupId>org.springframework.boot</groupId>
          <artifactId>spring-boot-starter-tomcat</artifactId>
        </exclusion>
      </exclusions>
    </dependency>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-undertow</artifactId>
    </dependency>"""),
            "src/main/resources/application.properties": "server.undertow.threads.worker=64\nserver.undertow.accesslog.dir=/logs\n"
                                                         "server.undertow.max-http-post-size=10MB\nserver.port=8081\n",
            "src/main/java/a/WebConfig.java": """
                package a;
                import org.springframework.boot.web.embedded.undertow.UndertowServletWebServerFactory;
                public class WebConfig {
                    UndertowServletWebServerFactory factory() { return new UndertowServletWebServerFactory(); }
                }
                """,
            "src/main/java/a/App.java": "package a;\npublic class App {}\n"})
        changes, todo = sm.fix_boot4_undertow(pr.root)
        p = pr["pom.xml"]
        self.assertNotIn("undertow", p)
        self.assertNotIn("spring-boot-starter-tomcat", p)
        self.assertNotIn("<exclusions>", p)
        self.assertIn("<artifactId>spring-boot-starter-web</artifactId>", p)
        props = pr["src/main/resources/application.properties"]
        self.assertIn("server.tomcat.threads.max=64", props)
        self.assertIn("server.tomcat.accesslog.directory=/logs", props)
        self.assertIn("server.port=8081", props)
        self.assertNotIn("server.undertow", props)
        self.assertTrue([x for x in todo if "max-http-post-size=10MB" in x], todo)
        self.assertTrue([x for x in todo if "WebConfig.java" in x and "UndertowServletWebServerFactory" in x], todo)
        self.assertFalse([x for x in todo if "App.java" in x], todo)
        pr.close()

    def test_undertow_to_tomcat_gradle(self):
        pr = Project({"build.gradle": """plugins { id 'org.springframework.boot' version '3.5.16' }
dependencies {
    implementation('org.springframework.boot:spring-boot-starter-web') {
        exclude module: 'spring-boot-starter-tomcat'
    }
    implementation 'org.springframework.boot:spring-boot-starter-undertow'
}
"""})
        changes, todo = sm.fix_boot4_undertow(pr.root)
        g = pr["build.gradle"]
        self.assertIn("    implementation('org.springframework.boot:spring-boot-starter-web')\n}", g)
        self.assertNotIn("undertow", g)
        self.assertNotIn("tomcat", g)
        pr.close()

    def test_no_undertow_no_change(self):
        pr = Project({"pom.xml": pom("<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId></dependency>"),
                      "src/main/resources/application.properties": "server.undertow.threads.worker=64\n"})
        self.assertEqual(sm.fix_boot4_undertow(pr.root), ([], []))
        pr.close()


class EncodingTest(unittest.TestCase):
    def test_latin1_properties_keep_their_encoding(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            props = root / "src/main/resources/application.properties"
            props.parent.mkdir(parents=True)
            original = "app.greeting=Grüß Gott, Österreich\nmanagement.trace.http.enabled=true\n"
            props.write_bytes(original.encode("latin-1"))
            import subprocess
            g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=root, capture_output=True)
            g("init", "-q"); g("add", "-A"); g("commit", "-qm", "base")
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
            props.write_bytes((original + 'springdoc.api-docs.path="/v3/api-docs"\n').encode("latin-1"))
            sm.fix_quoted_properties(root, base)          # used to crash: git show output decoded as UTF-8
            sm.fix_httptrace(root)                        # edits the file
            data = props.read_bytes()
            text = data.decode("latin-1")
            self.assertIn("Grüß Gott, Österreich", text)   # umlauts intact, still ISO-8859-1
            self.assertRaises(UnicodeDecodeError, data.decode, "utf-8")
            self.assertIn("springdoc.api-docs.path=/v3/api-docs", text)
            self.assertIn("management.httpexchanges.recording.enabled=true", text)

    def test_utf8_files_stay_utf8(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "A.java"
            p.write_text("// Größe\nclass A {}\n", encoding="utf-8")
            sm.write_file(p, sm.read(p).replace("class A", "class B"))
            self.assertEqual(p.read_text(encoding="utf-8"), "// Größe\nclass B {}\n")


class ImportOrderTest(unittest.TestCase):
    def test_inserted_in_sorted_position_and_group(self):
        src = ("package a;\n\nimport java.util.List;\nimport java.util.Map;\n\n"
               "import org.springframework.context.annotation.Bean;\nimport org.springframework.stereotype.Service;\n\nclass A {}\n")
        out = sm.add_import(src, "org.springframework.context.annotation.Configuration")
        self.assertIn("annotation.Bean;\nimport org.springframework.context.annotation.Configuration;\nimport org.springframework.stereotype", out)
        out = sm.add_import(out, "java.util.ArrayList")
        self.assertIn("import java.util.ArrayList;\nimport java.util.List;", out)
        out = sm.add_import(out, "org.springframework.web.filter.UrlHandlerFilter")
        self.assertIn("stereotype.Service;\nimport org.springframework.web.filter.UrlHandlerFilter;\n\nclass", out)


class SpringdocTest(unittest.TestCase):
    ROOT = """<project>
  <parent><groupId>{pg}</groupId><artifactId>{pa}</artifactId><version>1</version></parent>
  <groupId>com.acme</groupId><artifactId>root</artifactId><version>1</version><packaging>pom</packaging>
  <modules><module>web</module></modules>
  <properties><springdoc.version>1.7.0</springdoc.version></properties>
  {dm}
</project>
"""
    WEB = ("<project><parent><groupId>com.acme</groupId><artifactId>root</artifactId><version>1</version></parent><artifactId>web</artifactId>"
           "<dependencies><dependency><groupId>org.springdoc</groupId><artifactId>springdoc-openapi-ui</artifactId></dependency>"
           "<dependency><groupId>org.springdoc</groupId><artifactId>springdoc-openapi-security</artifactId></dependency></dependencies></project>")
    JAVA = ("package a;\nimport org.springdoc.core.models.GroupedOpenApi;\nimport org.springdoc.core.customizers.OpenApiCustomizer;\n"
            "class C { Object g(OpenApiCustomizer c) { return GroupedOpenApi.builder().addOpenApiCustomizer(c).build(); } }\n")
    DM = ("<dependencyManagement><dependencies><dependency><groupId>org.springdoc</groupId><artifactId>springdoc-openapi-ui</artifactId>"
          "<version>${springdoc.version}</version></dependency></dependencies></dependencyManagement>")

    def project(self, dm=True, parent=("org.springframework.boot", "spring-boot-starter-parent")):
        return Project({"pom.xml": self.ROOT.format(pg=parent[0], pa=parent[1], dm=self.DM if dm else ""), "web/pom.xml": self.WEB,
                        "web/src/main/java/a/C.java": self.JAVA})

    def test_boot27_stage_keeps_springdoc1_names(self):
        pr = self.project()
        sm.fix_springdoc(pr.root, "2.7")
        j = pr["web/src/main/java/a/C.java"]
        self.assertIn("import org.springdoc.core.GroupedOpenApi;", j)
        self.assertIn("OpenApiCustomiser", j)
        self.assertIn("addOpenApiCustomiser", j)
        self.assertIn("<springdoc.version>1.7.0</springdoc.version>", pr["pom.xml"])   # already a 1.x version
        pr.close()

    def test_boot35_upgrades_root_managed_property_and_artifacts(self):
        pr = self.project()
        sm.fix_springdoc(pr.root, "3.5")
        root, web = pr["pom.xml"], pr["web/pom.xml"]
        self.assertIn("<springdoc.version>2.8.17</springdoc.version>", root)
        self.assertIn("springdoc-openapi-starter-webmvc-ui", root)
        self.assertIn("springdoc-openapi-starter-webmvc-ui", web)
        self.assertNotIn("springdoc-openapi-security", web)                 # merged into springdoc 2
        self.assertIn("import org.springdoc.core.models.GroupedOpenApi;", pr["web/src/main/java/a/C.java"])
        self.assertEqual(sm.fix_springdoc(pr.root, "3.5"), [])            # idempotent
        pr.close()

    def test_version_from_company_parent_is_pinned_in_root(self):
        pr = self.project(dm=False, parent=("com.acme.platform", "acme-parent"))
        sm.fix_springdoc(pr.root, "4.1")
        root = pr["pom.xml"]
        self.assertIn("<artifactId>springdoc-openapi-starter-webmvc-ui</artifactId>\n        <version>3.0.3</version>", root)
        pr.close()


class BuilderTest(unittest.TestCase):
    def capture(self, **kw):
        seen = []
        old = sm.run
        sm.run = lambda cmd, cwd, log, env, **kw: seen.append(cmd) or 0
        try:
            b = sm.Builder(Path("."), "maven", {}, Path(tempfile.mkdtemp()), ["-s", "corp.xml"], None, **kw)
            b.rewrite("s", ["R"], ["a:b:1"], dry=False)
            b.verify("s")
        finally:
            sm.run = old
        return seen

    def test_frontend_skipped_only_for_openrewrite_by_default(self):
        rewrite, verify = self.capture()
        self.assertIn("-Dskip.npm", rewrite)
        self.assertIn("-Dskip.installnodenpm", rewrite)
        self.assertNotIn("-Dskip.npm", verify)          # your build gates still build the frontend
        self.assertIn("-Dspotless.check.skip=true", rewrite)   # no format/style gate while rewriting
        self.assertIn("-Dcheckstyle.skip=true", rewrite)
        self.assertIn("-Denforcer.skip=true", verify)            # ground truth: no gate may mask compile errors ...
        self.assertIn("clean", verify)
        self.assertIn("corp.xml", rewrite)
        self.assertEqual(rewrite[4], "clean")      # stale generated sources must not survive
        self.assertTrue(rewrite[5].endswith(":run"))

    def test_strict_gate_keeps_every_check(self):
        seen = []
        old = sm.run
        sm.run = lambda cmd, cwd, log, env, **kw: seen.append(cmd) or 0
        try:
            b = sm.Builder(Path("."), "maven", {}, Path(tempfile.mkdtemp()), ["-s", "corp.xml"], None)
            ok, _, _, _ = sm.run_strict_gate(Path("."), b, "s", ["ci", "strict"], True, Path("."))
        finally:
            sm.run = old
        self.assertTrue(ok)
        self.assertIn("-Pci,strict", seen[0])                    # ... the strict gate runs them all, with the CI profiles
        self.assertFalse([x for x in seen[0] if x in sm.QUALITY_SKIP])
        self.assertIn("corp.xml", seen[0])

    def test_skip_frontend_everywhere_and_no_fork(self):
        rewrite, verify = self.capture(skip_frontend=True, no_fork=True, rewrite_extra=["-Ddocker.skip"])
        self.assertIn("-Dskip.npm", verify)
        self.assertEqual(rewrite.count("-Dskip.npm"), 1)
        self.assertTrue(rewrite[4].endswith(":runNoFork"))
        self.assertIn("-Ddocker.skip", rewrite)
        self.assertNotIn("-Ddocker.skip", verify)

    def test_spotless_only_on_changed_files(self):
        seen = []
        old = sm.run
        log_dir = Path(tempfile.mkdtemp())
        def fake(cmd, cwd, log, env, **kw):
            seen.append(cmd)
            log.write_text("[ERROR] No plugin found for prefix 'spotless' in the current project" if len(seen) > 1 else "ok")
            return 0 if len(seen) == 1 else 1
        sm.run = fake
        try:
            b = sm.Builder(Path("."), "maven", {}, log_dir, [], None)
            self.assertEqual(b.format("s", ["web/src/main/java/a/B.java"]), ["formatted 1 changed file(s) with `spotless:apply`"])
            self.assertIn("-DspotlessFiles=.*/web/src/main/java/a/B\\.java", seen[0])
            self.assertIsNone(b.format("s2", ["x/Y.java"]))          # no Spotless in this build
            self.assertEqual(b.format("s3", ["x/Y.java"]), [])       # ... and not tried again
            self.assertEqual(len(seen), 2)
        finally:
            sm.run = old

    def test_rewrite_frontend_keeps_npm(self):
        rewrite, _ = self.capture(rewrite_frontend=True)
        self.assertNotIn("-Dskip.npm", rewrite)


class MultiModuleTest(unittest.TestCase):
    ROOT = """
        <project>
          <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>2.7.13</version></parent>
          <groupId>com.acme.shop</groupId><artifactId>shop-parent</artifactId><version>1.0.0</version><packaging>pom</packaging>
          <modules><module>core</module><module>web</module><module>worker</module></modules>
          <properties><java.version>11</java.version></properties>
          <dependencyManagement><dependencies>
            <dependency><groupId>com.acme.shop</groupId><artifactId>shop-core</artifactId><version>1.0.0</version></dependency>
            <dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-hystrix</artifactId><version>2.2.10.RELEASE</version></dependency>
          </dependencies></dependencyManagement>
        </project>
        """
    CHILD = """
        <project>
          <parent><groupId>com.acme.shop</groupId><artifactId>shop-parent</artifactId><version>1.0.0</version></parent>
          <artifactId>{a}</artifactId>
          <dependencies>{deps}</dependencies>
        </project>
        """

    def project(self):
        web = '<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId></dependency>'
        hx = '<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-netflix-hystrix</artifactId></dependency>'
        return Project({
            "pom.xml": self.ROOT,
            "core/pom.xml": self.CHILD.format(a="shop-core", deps=""),
            "web/pom.xml": self.CHILD.format(a="web", deps=web + '<dependency><groupId>com.acme.shop</groupId><artifactId>shop-core</artifactId><version>1.0.0</version></dependency>'),
            "worker/pom.xml": self.CHILD.format(a="worker", deps=hx),
            "web/src/main/java/a/web/WebApp.java": "package a.web;\n@SpringBootApplication\npublic class WebApp {}\n",
            "worker/src/main/java/a/worker/WorkerApp.java": "package a.worker;\nimport com.netflix.hystrix.contrib.javanica.annotation.HystrixCommand;\n"
                "@SpringBootApplication\npublic class WorkerApp {\n    @HystrixCommand(fallbackMethod = \"fb\")\n    public int x() { return 1; }\n"
                "    public int fb() { return 2; }\n}\n",
        })

    def test_own_modules_are_not_dependencies(self):
        pr = self.project()
        refs = {(r.group, r.artifact) for r in sm.collect_dependency_refs(pr.root)}
        self.assertNotIn(("com.acme.shop", "shop-parent"), refs)     # the children's parent is the build itself
        self.assertNotIn(("com.acme.shop", "shop-core"), refs)       # sibling module
        self.assertEqual([p.parent.name for p in sm.reactor_ancestors(pr.root, pr.root / "worker/pom.xml")], ["worker", pr.root.name])
        pr.close()

    def test_hystrix_in_child_cleans_root_management_and_puts_bom_in_root(self):
        pr = self.project()
        sm.cm_hystrix(pr.root)
        root, worker = pr["pom.xml"], pr["worker/pom.xml"]
        self.assertNotIn("hystrix", root)                                  # managed entry removed
        self.assertIn("spring-cloud-dependencies", root)                   # BOM added once, at the top
        self.assertNotIn("spring-cloud-dependencies", worker)
        self.assertIn("spring-cloud-starter-circuitbreaker-resilience4j", worker)
        self.assertNotIn("resilience4j", root)                             # not forced on every module
        self.assertNotIn("resilience4j", pr["web/pom.xml"])
        pr.close()

    def test_trailing_slash_only_for_web_apps(self):
        pr = self.project()
        sm.fix_trailing_slash(pr.root)
        self.assertTrue(pr.exists("web/src/main/java/a/web/TrailingSlashCompatibilityConfig.java"))
        self.assertFalse(pr.exists("worker/src/main/java/a/worker/TrailingSlashCompatibilityConfig.java"))
        pr.close()


class CompanyDependenciesTest(unittest.TestCase):
    """Classification works on files in the local Maven repo; MavenRepo.resolve is replaced by a no-op."""

    def repo(self, files: dict) -> "sm.MavenRepo":
        self.tmp = tempfile.TemporaryDirectory()
        local = Path(self.tmp.name)
        import zipfile
        for name, content in files.items():
            p = local / name
            p.parent.mkdir(parents=True, exist_ok=True)
            if name.endswith(".jar"):
                with zipfile.ZipFile(p, "w") as z:
                    for entry, data in content.items():
                        z.writestr(entry, data)
            else:
                p.write_text(content, encoding="utf-8")
        r = sm.MavenRepo(Path("."), "mvn", [], {}, local)
        r._local = local
        r.resolve = lambda items, name, update=False: None
        return r

    @staticmethod
    def pom(g, a, v, parent=None, deps=""):
        par = f"<parent><groupId>{parent[0]}</groupId><artifactId>{parent[1]}</artifactId><version>{parent[2]}</version></parent>" if parent else ""
        return f"<project>{par}<groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version><dependencies>{deps}</dependencies></project>"

    def test_classification_and_plan(self):
        boot = "org.springframework.boot", "spring-boot-starter-parent"
        files = {
            "com/acme/acme-parent/maven-metadata-company.xml": "<versions><version>1.0</version><version>2.0</version><version>3.0</version></versions>",
            "com/acme/acme-parent/1.0/acme-parent-1.0.pom": self.pom("com.acme", "acme-parent", "1.0", (*boot, "2.7.18")),
            "com/acme/acme-parent/2.0/acme-parent-2.0.pom": self.pom("com.acme", "acme-parent", "2.0", (*boot, "3.5.16")),
            "com/acme/acme-parent/3.0/acme-parent-3.0.pom": self.pom("com.acme", "acme-parent", "3.0", (*boot, "4.1.3")),
            # a starter without Boot in its POM: classified from the jar (javax + spring.factories -> Boot 2)
            "com/acme/web-lib/maven-metadata-company.xml": "<versions><version>1.1</version><version>1.5</version></versions>",
            "com/acme/web-lib/1.1/web-lib-1.1.pom": self.pom("com.acme", "web-lib", "1.1"),
            "com/acme/web-lib/1.1/web-lib-1.1.jar": {"META-INF/spring.factories": "org.springframework.boot.autoconfigure.EnableAutoConfiguration=a.B",
                                                    "a/B.class": b"\xca\xfe javax/servlet/Filter"},
            "com/acme/web-lib/1.5/web-lib-1.5.pom": self.pom("com.acme", "web-lib", "1.5"),
            "com/acme/web-lib/1.5/web-lib-1.5.jar": {"META-INF/spring/org.springframework.boot.autoconfigure.AutoConfiguration.imports": "a.B",
                                                    "a/B.class": b"\xca\xfe jakarta/servlet/Filter"},
            # only ever built for Boot 2
            "com/acme/old-lib/maven-metadata-company.xml": "<versions><version>0.9</version></versions>",
            "com/acme/old-lib/0.9/old-lib-0.9.pom": self.pom("com.acme", "old-lib", "0.9", ("com.acme", "acme-parent", "1.0")),
            # plain utility library: no Spring coupling
            "com/acme/util/maven-metadata-company.xml": "<versions><version>4.0</version></versions>",
            "com/acme/util/4.0/util-4.0.pom": self.pom("com.acme", "util", "4.0"),
            "com/acme/util/4.0/util-4.0.jar": {"u/U.class": b"\xca\xfe java/lang/String"},
        }
        r = self.repo(files)
        pr = Project({"pom.xml": """
            <project>
              <parent><groupId>com.acme</groupId><artifactId>acme-parent</artifactId><version>1.0</version></parent>
              <groupId>com.acme</groupId><artifactId>shop</artifactId>
              <properties><web.version>1.1</web.version></properties>
              <dependencies>
                <dependency><groupId>com.acme</groupId><artifactId>web-lib</artifactId><version>${web.version}</version></dependency>
                <dependency><groupId>com.acme</groupId><artifactId>old-lib</artifactId><version>0.9</version></dependency>
                <dependency><groupId>com.acme</groupId><artifactId>util</artifactId><version>4.0</version></dependency>
                <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId></dependency>
              </dependencies>
            </project>
            """})
        plan = sm.detect_dependency_plan(pr.root, r, "4.1", [], say_=lambda m: None)
        by = {d["coordinate"]: d for d in plan["dependencies"]}
        self.assertEqual(by["com.acme:acme-parent"]["upgrades"], {"3.5": "2.0", "4.0": "3.0", "4.1": "3.0"})
        self.assertEqual(by["com.acme:web-lib"]["upgrades"]["3.5"], "1.5")
        self.assertIn("spring.factories", by["com.acme:web-lib"]["builtAgainst"]["1.1"])
        self.assertTrue(by["com.acme:old-lib"]["status"].startswith("NO compatible version"))
        self.assertTrue(by["com.acme:util"]["status"].startswith("no Spring"))
        self.assertNotIn("org.springframework.boot:spring-boot-starter-web", by)

        sm.apply_dependency_plan(pr.root, plan, "3.5")
        pom = pr["pom.xml"]
        self.assertIn("<web.version>1.5</web.version>", pom)
        self.assertIn("<artifactId>acme-parent</artifactId><version>2.0</version>", pom)
        sm.apply_dependency_plan(pr.root, plan, "4.1")
        self.assertIn("<artifactId>acme-parent</artifactId><version>3.0</version>", pr["pom.xml"])
        pr.close()
        self.tmp.cleanup()

    def test_openjpa_and_hibernate_libraries(self):
        boot = "org.springframework.boot", "spring-boot-starter-parent"
        dep = lambda g, a, v="": f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId>{f'<version>{v}</version>' if v else ''}</dependency>"
        files = {
            "com/acme/persistence/maven-metadata-company.xml":
                "<versions><version>1.0</version><version>1.1</version><version>2.0</version></versions>",
            # 1.0: built on OpenJPA (enhanced entity -> PersistenceCapable in the bytecode)
            "com/acme/persistence/1.0/persistence-1.0.pom": self.pom("com.acme", "persistence", "1.0", (*boot, "2.7.18"),
                                                                     dep("org.apache.openjpa", "openjpa", "3.2.2")),
            "com/acme/persistence/1.0/persistence-1.0.jar": {"p/E.class": b"\xca\xfe org/apache/openjpa/enhance/PersistenceCapable javax/persistence/Entity"},
            # 1.1: same Boot 2.7 / javax line, but on Hibernate 5
            "com/acme/persistence/1.1/persistence-1.1.pom": self.pom("com.acme", "persistence", "1.1", (*boot, "2.7.18"),
                                                                     dep("org.hibernate", "hibernate-core")),
            "com/acme/persistence/1.1/persistence-1.1.jar": {"p/E.class": b"\xca\xfe org/hibernate/Session javax/persistence/Entity"},
            # 2.0: Boot 3.5, Hibernate 6, calls Hibernate APIs
            "com/acme/persistence/2.0/persistence-2.0.pom": self.pom("com.acme", "persistence", "2.0", (*boot, "3.5.16"),
                                                                     dep("org.hibernate.orm", "hibernate-core")),
            "com/acme/persistence/2.0/persistence-2.0.jar": {"p/E.class": b"\xca\xfe org/hibernate/Session jakarta/persistence/Entity"},
        }
        r = self.repo(files)
        pr = Project({"pom.xml": """
            <project>
              <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>2.7.18</version></parent>
              <groupId>com.acme</groupId><artifactId>app</artifactId>
              <dependencies>
                <dependency><groupId>com.acme</groupId><artifactId>persistence</artifactId><version>1.0</version></dependency>
              </dependencies>
            </project>
            """})
        plan = sm.detect_dependency_plan(pr.root, r, "4.1", [], say_=lambda m: None)
        d = plan["dependencies"][0]
        self.assertTrue(plan["openjpaViaDependencies"])
        self.assertEqual(plan["lines"][0], sm.HIBERNATE_LINE)
        self.assertTrue(d["usesOpenJPA"])
        self.assertIn("OpenJPA", d["builtAgainst"]["1.0"])
        self.assertIn("Hibernate 5", d["builtAgainst"]["1.1"])
        # OpenJPA stage gets the Hibernate-based 2.7 build, Boot 3.5 gets 2.0; nothing was built for Boot 4
        self.assertEqual(d["upgrades"].get(sm.HIBERNATE_LINE), "1.1")
        self.assertEqual(d["upgrades"].get("3.5"), "2.0")
        self.assertNotIn("4.0", d["upgrades"])
        self.assertIn("nothing built for Boot 4.0, 4.1", d["status"])
        sm.apply_dependency_plan(pr.root, plan, sm.HIBERNATE_LINE)
        self.assertIn("<version>1.1</version>", pr["pom.xml"])
        pr.close()
        self.tmp.cleanup()

    def test_hibernate6_library_on_boot4_is_flagged(self):
        boot = "org.springframework.boot", "spring-boot-starter-parent"
        files = {
            "com/acme/repo/maven-metadata-company.xml": "<versions><version>1.0</version><version>2.0</version></versions>",
            "com/acme/repo/1.0/repo-1.0.pom": self.pom("com.acme", "repo", "1.0", (*boot, "3.5.16")),
            "com/acme/repo/1.0/repo-1.0.jar": {"p/R.class": b"\xca\xfe org/hibernate/Session jakarta/persistence/Entity"},
            # 2.0: jakarta, no Boot in the POM (line unknown), built against Hibernate 6
            "com/acme/repo/2.0/repo-2.0.pom": self.pom("com.acme", "repo", "2.0", None,
                                                       "<dependency><groupId>org.hibernate.orm</groupId><artifactId>hibernate-core</artifactId><version>6.6.1.Final</version></dependency>"),
            "com/acme/repo/2.0/repo-2.0.jar": {"p/R.class": b"\xca\xfe org/hibernate/Session jakarta/persistence/Entity"},
        }
        r = self.repo(files)
        pr = Project({"pom.xml": "<project><parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId>"
                                 "<version>3.5.16</version></parent><groupId>com.acme</groupId><artifactId>app</artifactId><dependencies>"
                                 "<dependency><groupId>com.acme</groupId><artifactId>repo</artifactId><version>1.0</version></dependency>"
                                 "</dependencies></project>"})
        d = sm.detect_dependency_plan(pr.root, r, "4.1", [], say_=lambda m: None)["dependencies"][0]
        self.assertEqual(d["upgrades"].get("4.1"), "2.0")
        self.assertIn("built for Hibernate 6", d["status"])
        pr.close()
        self.tmp.cleanup()

    def test_local_repository_and_slow_repositories(self):
        pr = Project({"settings.xml": "<settings><localRepository>${user.home}/corp-m2</localRepository></settings>",
                      "build.log": "[WARNING] Could not transfer metadata com.acme:x/maven-metadata.xml from/to central "
                                   "(https://repo.maven.apache.org/maven2): Connect timed out\n"
                                   "[INFO] Downloaded from company: ...\n"})
        self.assertEqual(sm.local_repository(["-s", str(pr.root / "settings.xml")], {}), Path.home() / "corp-m2")
        self.assertEqual(sm.local_repository(["-Dmaven.repo.local=/x/repo"], {}), Path("/x/repo"))
        probs = sm.repository_problems(pr.root / "build.log")
        self.assertEqual(list(probs), ["central (https://repo.maven.apache.org/maven2)"])
        self.assertIn("timed out", probs["central (https://repo.maven.apache.org/maven2)"])
        pr.close()

    def test_interactive_choice_and_gradle(self):
        plan = {"target": "3.5", "dependencies": [
            {"coordinate": "com.acme:lib", "kind": "dependency", "current": "1.0", "status": "upgrade",
             "builtAgainst": {"1.0": "Boot 2.7", "2.0": "Boot 3.5"}, "upgrades": {"3.5": "2.0"}}]}
        answers = iter(["2.1"])
        sm.interactive_plan(plan, inp=lambda prompt: next(answers), out=lambda *x: None)
        self.assertEqual(plan["dependencies"][0]["upgrades"]["3.5"], "2.1")
        pr = Project({"build.gradle": "dependencies {\n    implementation 'com.acme:lib:1.0'\n}\n"})
        sm.apply_dependency_plan(pr.root, plan, "3.5")
        self.assertIn("'com.acme:lib:2.1'", pr["build.gradle"])
        pr.close()


class EntityClassFixesTest(unittest.TestCase):
    """fix_entity_constructors, fix_null_primitives, fix_entity_dates, fix_orphan_setters, fix_shared_collections."""
    FIXERS = ("fix_entity_constructors", "fix_null_primitives", "fix_entity_dates", "fix_orphan_setters", "fix_shared_collections")
    HEAD = "package a;\n\nimport java.util.*;\nimport javax.persistence.*;\n\n"

    def run_all(self, files):
        pr = Project({"pom.xml": pom(), **{f"src/main/java/a/{k}.java": v for k, v in files.items()}})
        changes, todo = [], []
        for name in self.FIXERS:
            c, t = getattr(sm, name)(pr.root)
            changes += c
            todo += t
        for name in self.FIXERS:
            self.assertEqual([], getattr(sm, name)(pr.root)[0], name + " is not idempotent")
        return pr, changes, todo

    def test_constructor(self):
        pr, _, todo = self.run_all({
            "A": self.HEAD + "@Entity\npublic class A {\n    @Id\n    private Long id;\n\n    /** New. */\n    public A(Long id) {\n        this.id = id;\n    }\n}\n",
            "B": self.HEAD + "import lombok.Builder;\n@Builder\n@Entity\npublic class B {\n    @Id\n    private Long id;\n}\n",
            "C": self.HEAD + "@Entity\npublic class C {\n    @Id\n    private Long id;\n    C() {}\n    C(Long id) { this.id = id; }\n}\n",
            "K": self.HEAD + "public class K implements java.io.Serializable {\n    private Long a;\n    public K(Long a) {\n        this.a = a;\n    }\n}\n",
            "D": self.HEAD + "@Entity\n@IdClass(K.class)\npublic class D {\n    @Id\n    private Long a;\n}\n"})
        self.assertIn("    protected A() {\n    }\n\n    /** New. */\n    public A(Long id) {", pr["src/main/java/a/A.java"])
        self.assertIn("@NoArgsConstructor(access = AccessLevel.PROTECTED)\n@AllArgsConstructor(access = AccessLevel.PRIVATE)\n@Builder",
                      pr["src/main/java/a/B.java"])
        self.assertNotIn("protected", pr["src/main/java/a/C.java"])
        self.assertIn("    protected K() {\n    }\n", pr["src/main/java/a/K.java"])
        self.assertEqual([], todo)
        pr.close()

    def test_primitives(self):
        pr, _, todo = self.run_all({"A": self.HEAD + """\
@Entity
public class A {
    @Id
    private long id;
    @Version
    private int ver;
    @Column(nullable = false)
    private int must;
    private int cnt;
    private long total = 5;
    private boolean active;
    private double rate;
    private int inner;

    public int getCnt() { return cnt; }
    public void setCnt(int cnt) { this.cnt = cnt; }
    public long getTotal() { return this.total; }
    public void setTotal(long value) { total = value; }
    public boolean isActive() { return active; }
    public void setActive(boolean active) { this.active = active; }

    public void add(int n) {
        cnt++;
        this.total += n;
        rate = n;
        if (active && cnt == n) {
            total = 0;
        }
    }

    public boolean same(A other) { return cnt == other.cnt && rate == 1; }
    public int next() { return inner++; }
}
"""})
        got = pr["src/main/java/a/A.java"]
        for x in ("private long id;", "private int ver;", "private int must;", "private Integer cnt = 0;", "private Long total = 5L;",
                  "private Boolean active = false;", "private Double rate = 0d;", "return cnt == null ? 0 : cnt; }",
                  "return total == null ? 0 : total; }", "return active != null && active; }", "{ this.cnt = cnt; }", "{ total = value; }",
                  "cnt = getCnt() + 1;", "this.total = (long) (getTotal() + (n));", "rate = (double) (n);",
                  "if (isActive() && getCnt() == n) {", "total = 0L;", "getCnt() == other.getCnt() && (rate == null ? 0 : rate) == 1",
                  "private int inner;"):
            self.assertIn(x, got)
        self.assertEqual(1, len(todo), todo)
        self.assertIn("A.inner", todo[0])
        pr.close()

    def test_primitives_lombok_and_ddl(self):
        pr = Project({"pom.xml": pom(), "src/main/resources/db.sql": "create table A (id bigint not null, cnt integer not null, n integer);",
                      "src/main/java/a/A.java": self.HEAD + "import lombok.Data;\n@Data\n@Entity\npublic class A {\n    @Id\n    private long id;\n"
                                                             "    private int cnt;\n    private int n;\n    private boolean on;\n}\n"})
        sm.fix_null_primitives(pr.root)
        got = pr["src/main/java/a/A.java"]
        self.assertIn("private int cnt;", got)                                                   # NOT NULL in the DDL
        self.assertIn("    public int getN() {\n        return n == null ? 0 : n;\n    }\n", got)
        self.assertIn("    public boolean isOn() {\n        return on != null && on;\n    }\n", got)
        self.assertIn("    public void setN(int n) {\n        this.n = n;\n    }\n", got)
        self.assertEqual([], sm.fix_null_primitives(pr.root)[0])
        pr.close()

    def test_dates(self):
        ent = self.HEAD + ("@Entity\npublic class A {\n    @Id\n    private long id;\n    @Temporal(TemporalType.DATE)\n    private Date d;\n%s"
                           "    @Version\n    private Date ver;\n}\n")
        pr, _, _ = self.run_all({"A": ent % "", "B": (ent % "    private Date ts;\n    @PostLoad\n    void x() {\n        id = 1;\n    }\n").replace("class A", "class B")})
        a, b = pr["src/main/java/a/A.java"], pr["src/main/java/a/B.java"]
        self.assertIn("    @PostLoad\n    private void plainDatesOfA() {\n        if (d != null) {\n            d = new Date(d.getTime());\n        }\n    }\n}", a)
        self.assertNotIn("DynamicUpdate", a)
        self.assertIn("    void x() {\n        if (d != null) {\n            d = new Date(d.getTime());\n        }\n        if (ts != null) {", b)
        self.assertIn("@DynamicUpdate\n@Entity", b)
        self.assertEqual(1, b.count("@PostLoad"))
        self.assertNotIn("ver = new", b)
        pr.close()

    def test_orphan_setter_and_shared_collections(self):
        pr, _, todo = self.run_all({
            "A": self.HEAD + "@Entity\npublic class A {\n    @Id\n    private Long id;\n    @OneToMany(orphanRemoval = true)\n    private List<B> bs;\n"
                             "    @ElementCollection\n    private Set<String> tags;\n"
                             "    public List<B> getBs() { return bs; }\n    public void setBs(List<B> bs) {\n        this.bs = bs;\n    }\n"
                             "    public Set<String> getTags() { return tags; }\n    public void setTags(Set<String> tags) { this.tags = tags; }\n}\n",
            "B": self.HEAD + "@Entity\npublic class B {\n    @Id\n    private Long id;\n}\n",
            "S": "package a;\n\nimport org.springframework.beans.BeanUtils;\n\nclass S {\n    void copy(A p, A q, Dto dto) {\n        q.setTags(p.getTags());\n"
                 "        dto.setTags(p.getTags());\n        q.setTags(q.getTags());\n    }\n\n    A clone(A p) {\n        A q = new A();\n"
                 "        BeanUtils.copyProperties(p, q, \"id\", \"bs\");\n        return q;\n    }\n}\n"})
        a, s = pr["src/main/java/a/A.java"], pr["src/main/java/a/S.java"]
        self.assertIn("        if (this.bs instanceof PersistentCollection && this.bs != bs) {\n", a)
        self.assertIn("            List<B> elements = bs == null ? new ArrayList<>() : new ArrayList<>(bs);\n            this.bs.clear();\n"
                      "            this.bs.addAll(elements);\n        } else {\n            this.bs = bs;\n        }\n    }\n", a)
        self.assertIn("public void setTags(Set<String> tags) { this.tags = tags; }", a)
        self.assertIn("        q.setTags(p.getTags() == null ? null : new LinkedHashSet<>(p.getTags()));\n        dto.setTags(p.getTags());\n"
                      "        q.setTags(q.getTags());\n", s)
        self.assertIn("\"bs\");\n        q.setTags(p.getTags() == null ? null : new LinkedHashSet<>(p.getTags()));\n        return q;", s)
        self.assertIn("import java.util.LinkedHashSet;", s)
        self.assertEqual([], todo)
        pr.close()

    def test_merge_of_new_objects_keeps_unset_values(self):
        ent = self.HEAD + ("@Entity\npublic class A {\n    @Id\n    private Long id;\n    private String name;\n    public void setId(Long id) { this.id = id; }\n"
                           "    public void setName(String name) { this.name = name; }\n}\n")
        files = {"A": ent, "ARepository": "package a;\ninterface ARepository extends org.springframework.data.jpa.repository.JpaRepository<A, Long> {}\n",
                 "AController": "package a;\n\nclass AController {\n    AService service;\n    A put(@org.springframework.web.bind.annotation.RequestBody A a) {\n"
                                "        return service.save(a);\n    }\n}\n",
                 "AService": """\
package a;

import javax.transaction.Transactional;

class AService {
    private final ARepository repository;

    AService(ARepository repository) {
        this.repository = repository;
    }

    A save(A a) {
        return repository.save(a);
    }

    void loaded(Long id) {
        A a = repository.findById(id).get();
        a.setName(null);
        repository.save(a);
        both(a);
    }

    void dto(Dto dto) {
        repository.save(toEntity(dto));
        both(toEntity(dto));
    }

    void both(A a) {
        repository.save(a);
    }

    A toEntity(Dto dto) {
        A a = new A();
        a.setId(dto.getId());
        return a;
    }

    void created() {
        A a = new A();
        repository.save(a);
    }
}
""", "Dao": "package a;\nimport javax.persistence.EntityManager;\nclass Dao {\n    EntityManager em;\n    void x() {\n        A a = new A();\n        a.setId(1L);\n"
            "        em.merge(a);\n    }\n}\n"}
        pr = Project({"pom.xml": pom(), **{f"src/main/java/a/{k}.java": v for k, v in files.items()}})
        changes, todo = sm.fix_merge_unset_values(pr.root)
        s, d = pr["src/main/java/a/AService.java"], pr["src/main/java/a/Dao.java"]
        self.assertIn("return repository.save(MergeValues.keepUnset(entityManager, a));", s)
        self.assertIn("        a.setName(null);\n        repository.save(a);\n", s)
        self.assertIn("repository.save(MergeValues.keepUnset(entityManager, toEntity(dto)));", s)
        self.assertIn("    void both(A a) {\n        repository.save(a);\n", s)
        self.assertIn("        A a = new A();\n        repository.save(a);\n", s)
        self.assertIn("    private final ARepository repository;\n\n    @PersistenceContext\n    private EntityManager entityManager;\n", s)
        self.assertIn("import a.hibernate.MergeValues;\n", s) if "import a.hibernate" in s else self.assertIn(".MergeValues;", s)
        self.assertIn("em.merge(MergeValues.keepUnset(em, a));", d)
        self.assertEqual(1, len(todo), todo)
        self.assertIn("gets new objects from some callers", todo[0])
        self.assertEqual([], sm.fix_merge_unset_values(pr.root)[0])
        pr.close()

    def test_boot_style_settings_are_recognised(self):
        self.assertEqual({"openjpa.jdbc.SynchronizeMappings": "buildSchema(ForeignKeys=true)"},
                         sm.parse_openjpa_settings("spring.jpa.properties.openjpa.jdbc.SynchronizeMappings=buildSchema(ForeignKeys=true)\n"))
        self.assertEqual({"openjpa.Log": "none", "openjpa.jdbc.DBDictionary": "db2(batchLimit=100)"},
                         sm.parse_openjpa_settings("spring:\n  jpa:\n    properties:\n      openjpa:\n        Log: none\n        jdbc:\n"
                                                   "          DBDictionary: 'db2(batchLimit=100)'\n    show-sql: true\n"))

    def test_no_foreign_keys_in_generated_schema(self):
        files = {"pom.xml": pom(), "src/main/java/a/A.java": self.HEAD + "@Entity\npublic class A {\n    @Id\n    private Long id;\n}\n"}
        pr = Project(files)
        sm.fix_ddl_foreign_keys(pr.root)
        self.assertIn("hibernate.hbm2ddl.default_constraint_mode=NO_CONSTRAINT", pr["src/main/resources/hibernate.properties"])
        self.assertEqual([], sm.fix_ddl_foreign_keys(pr.root)[0])
        pr.close()
        pr = Project({**files, "src/main/resources/application.properties":
                      "spring.jpa.properties.openjpa.jdbc.SynchronizeMappings=buildSchema(ForeignKeys=true)\n"})
        self.assertEqual(([], []), sm.fix_ddl_foreign_keys(pr.root))
        pr.close()



if __name__ == "__main__":
    unittest.main()


class CodeLeftoversTest(unittest.TestCase):
    def test_lombok_equals_through_getters(self):
        pr = Project({
            "src/main/java/a/A.java": "package a;\nimport lombok.*;\n@Entity\n@Getter\n@EqualsAndHashCode(doNotUseGetters = true, callSuper = false)\n"
                                      "public class A {\n  @Id private Long id;\n}\n",
            "src/main/java/a/B.java": "package a;\nimport lombok.EqualsAndHashCode;\n@Entity\n@EqualsAndHashCode(of = {\"code\"})\npublic class B {\n"
                                      "  @Id private Long id;\n  private String code;\n  public Long getId() { return id; }\n}\n",
            "src/main/java/a/C.java": "package a;\nimport lombok.EqualsAndHashCode;\n@Entity\n@EqualsAndHashCode\npublic class C {\n"
                                      "  @Id private Long id;\n  @EqualsAndHashCode.Exclude private String x;\n  public Long getId() { return id; }\n}\n"})
        changes, todo = sm.fix_lombok_entity_equals(pr.root)
        self.assertIn("@EqualsAndHashCode(callSuper = false)", pr["src/main/java/a/A.java"])
        b = pr["src/main/java/a/B.java"]
        self.assertIn("@Getter(AccessLevel.PROTECTED)", b)
        self.assertIn("import lombok.AccessLevel;", b)
        self.assertNotIn("@Getter", pr["src/main/java/a/C.java"])          # every equals field has a getter
        self.assertEqual(sm.fix_lombok_entity_equals(pr.root), ([], []))
        pr.close()

    def test_long_ids_converted(self):
        pr = Project({
            "src/main/java/a/Typ.java": "package a;\n@Entity\npublic class Typ {\n  @Id private Short id;\n}\n",
            "src/main/java/a/Dto.java": "package a;\n@Data\npublic class Dto {\n  private Long typId;\n}\n",
            "src/main/java/a/S.java": "package a;\nclass S {\n"
                                      "  Typ a(EntityManager em, Long id) { return em.find(Typ.class, id); }\n"
                                      "  Typ b(EntityManager em, long id) { return em.getReference(Typ.class, id); }\n"
                                      "  Typ c(EntityManager em, Dto d) { return em.find(Typ.class, d.getTypId()); }\n"
                                      "  Typ d(EntityManager em, Short id) { return em.find(Typ.class, id); }\n"
                                      "  void e(EntityManager em, List<Short> ids) { ids.forEach(id -> em.find(Typ.class, id)); }\n}\n"})
        sm.fix_id_literal_types(pr.root)
        s = pr["src/main/java/a/S.java"]
        self.assertIn("em.find(Typ.class, id.shortValue())", s)
        self.assertIn("em.getReference(Typ.class, (short) id)", s)
        self.assertIn("em.find(Typ.class, d.getTypId().shortValue())", s)
        self.assertIn("Typ d(EntityManager em, Short id) { return em.find(Typ.class, id); }", s)
        self.assertIn("ids.forEach(id -> em.find(Typ.class, id))", s)          # lambda parameter: untouched
        pr.close()

    def test_provider_checks_reduced(self):
        src = """package a;
class T {
  Object a(EntityManager em) {
    if (JpaUtil.isHibernateJpaProvider(em)) {
      return em.unwrap(Session.class);
    }
    Object o = openJpa(em);
    return o;
  }
  void b(EntityManager em, boolean x) {
    if (JpaUtil.isHibernateJpaProvider(em) && x)
      em.flush();
    if (!JpaUtil.isHibernateJpaProvider(em) || x) {
      em.clear();
    }
    if (JpaUtil.isOpenJpaProvider(em)) em.detach(this); else em.refresh(this);
    if (JpaUtil.isOpenJpaProvider(em)) {
      a();
    } else if (x) {
      b();
    }
  }
  String c(EntityManager em) {
    String s = JpaUtil.isHibernateJpaProvider(em) ? "hib" : "oj";
    return !JpaUtil.isHibernateJpaProvider(em) ? f(1, 2) : g(3, x ? 1 : 2);
  }
}
"""
        pr = Project({"src/test/java/a/T.java": src})
        sm.fix_provider_branches(pr.root)
        out = pr["src/test/java/a/T.java"]
        self.assertIn("  Object a(EntityManager em) {\n    return em.unwrap(Session.class);\n  }", out)   # dead OpenJPA tail dropped
        self.assertIn("    if (x)\n      em.flush();\n    if (x) {\n      em.clear();\n    }\n    em.refresh(this);\n"
                      "    if (x) {\n      b();\n    }", out)
        self.assertIn('String s = "hib";', out)
        self.assertIn("return g(3, x ? 1 : 2);", out)
        self.assertNotIn("JpaUtil", out)
        self.assertEqual(sm.fix_provider_branches(pr.root), ([], []))
        pr.close()

    def test_dependent_on_many_to_one(self):
        pr = Project({"src/main/java/a/E.java": """package a;
import javax.persistence.*;
import org.apache.openjpa.persistence.Dependent;
import org.apache.openjpa.persistence.ElementDependent;
@Entity
public class E {
  @Dependent
  @ManyToOne(cascade = CascadeType.PERSIST)
  private Adresse adresse;
  @ElementDependent
  @ManyToMany
  private List<Tag> tags;
}
"""})
        changes, todo = sm.cm_openjpa_annotations(pr.root)
        e = pr["src/main/java/a/E.java"]
        self.assertIn("@ManyToOne(cascade = {CascadeType.PERSIST, CascadeType.REMOVE})", e)
        self.assertIn("@ManyToMany(cascade = CascadeType.REMOVE)", e)
        self.assertNotIn("openjpa", e)
        self.assertFalse([t for t in todo if "by hand" in t], todo)
        pr.close()

    def test_query_fetch_group_to_load_graph(self):
        pr = Project({"src/main/java/a/R.java": """package a;
import javax.persistence.*;
import org.apache.openjpa.persistence.OpenJPAPersistence;
class R {
  @PersistenceContext EntityManager em;
  List<Foo> b() {
    TypedQuery<Foo> q = em.createNamedQuery("Foo.all", Foo.class);
    OpenJPAPersistence.cast(q).getFetchPlan().addFetchGroup("detail");
    return q.getResultList();
  }
}
"""})
        changes, todo = sm.cm_openjpa_api(pr.root)
        r = pr["src/main/java/a/R.java"]
        self.assertIn('q.setHint("javax.persistence.loadgraph", em.getEntityGraph("detail"));', r)
        self.assertNotIn("openjpa", r)
        self.assertNotIn("org.hibernate.query.Query", r)  # only needed for the unwrap that went away
        self.assertEqual(todo, [])
        pr.close()

    def test_detached_lazy_assertions(self):
        pr = Project({
            "src/main/java/a/Basis.java": "package a;\n@MappedSuperclass\npublic abstract class Basis {\n"
                                          "  @ManyToOne(fetch = FetchType.LAZY)\n  private Vollzug vollzug;\n}\n",
            "src/main/java/a/Unternehmen.java": "package a;\n@Entity\npublic class Unternehmen extends Basis {\n  @Id private Long id;\n"
                                                "  @OneToMany(mappedBy = \"u\")\n  private List<Adresse> adressen;\n  @ManyToOne\n  private Typ typ;\n}\n",
            "src/test/java/a/UTest.java": """package a;
import static org.junit.Assert.assertNull;
class UTest {
  void loaded() {
    Unternehmen unt = repo.loadById(id);
    entityManager.clear();
    assertThat(unt.getAdressen()).isNull();
    assertThat(unt.getVollzug()).as("lazy").isNull();
    assertThat(unt.getTyp()).isNull();
    assertNull("m", unt.getAdressen());
  }
  void stillManaged() {
    Unternehmen unt = repo.loadById(id);
    assertThat(unt.getAdressen()).isNull();
  }
}
"""})
        sm.fix_detached_lazy_assertions(pr.root)
        t = pr["src/test/java/a/UTest.java"]
        self.assertIn("assertThat(Hibernate.isInitialized(unt.getAdressen())).isFalse();", t)
        self.assertIn('assertThat(unt.getVollzug() == null || !Hibernate.isInitialized(unt.getVollzug())).as("lazy").isTrue();', t)
        self.assertIn("assertThat(unt.getTyp()).isNull();", t)                   # eager: OpenJPA loaded it too
        self.assertIn('assertFalse("m", Hibernate.isInitialized(unt.getAdressen()));', t)
        self.assertIn("import static org.junit.Assert.assertFalse;", t)
        self.assertNotIn("import static org.junit.Assert.assertNull;", t)
        self.assertIn("  void stillManaged() {\n    Unternehmen unt = repo.loadById(id);\n    assertThat(unt.getAdressen()).isNull();", t)
        pr.close()


class Jackson2JsonTest(unittest.TestCase):
    APP = """
        package a;

        @SpringBootApplication
        public class App {}
        """
    PERSON = """
        package a.dto;

        import java.util.Locale;
        import lombok.Data;

        @Data
        public class Person {
            private String PLZ;
            private String name;
            private Locale locale;

            public enum Kind { A, B }
        }
        """
    DTO = """
        package a.dto;

        public class Dto {
            private String url;
            public String getURL() { return url; }
            public void setURL(String url) { this.url = url; }
            public String getName() { return url; }
            public static String getXY() { return null; }
            @JsonProperty("ab") public String getAB() { return null; }
        }
        """

    def test_names(self):
        for s, j2, j3 in (("URL", "url", "URL"), ("SVNummer", "svnummer", "SVNummer"), ("xValue", "xValue", None), ("Name", "name", "name")):
            self.assertEqual((j2, j3), (sm._jackson2_name(s), sm._jackson3_name(s)), s)

    def test_property_and_configuration(self):
        pr = Project({"pom.xml": pom(), "src/main/java/a/App.java": self.APP, "src/main/java/a/dto/Person.java": self.PERSON,
                      "src/main/java/a/dto/Dto.java": self.DTO, "src/main/resources/application.properties": "server.port=8080\n"})
        renamed, locales = sm._jackson3_differences(pr.root)
        self.assertEqual(["Dto.getURL()", "Dto.setURL()", "Person.PLZ (Lombok)"], sorted(renamed))
        self.assertEqual(["Person.locale"], locales)
        changes, todo = sm.fix_jackson2_json(pr.root)
        self.assertEqual((2, []), (len(changes), todo))
        self.assertIn("spring.jackson.use-jackson2-defaults=true", pr["src/main/resources/application.properties"])
        java = pr["src/main/java/a/Jackson2JsonConfiguration.java"]
        for part in ("package a;", "builder.accessorNaming(new Jackson2Naming());", "public AccessorNamingStrategy forBuilder(",
                     'addModule(new SimpleModule("jackson2-locale").addSerializer(Locale.class, ToStringSerializer.instance))',
                     "import tools.jackson.databind.annotation.JsonPOJOBuilder;"):
            self.assertIn(part, java)
        self.assertEqual(([], []), sm.fix_jackson2_json(pr.root))
        (pr.root / "src/main/java/a/Jackson2JsonConfiguration.java").unlink()      # removed on purpose: stays removed
        self.assertEqual(([], []), sm.fix_jackson2_json(pr.root))
        pr.close()

    def test_only_applications_with_json(self):
        mod = ("<project><parent><groupId>g</groupId><artifactId>root</artifactId><version>1</version></parent><artifactId>{}</artifactId>"
               "<dependencies><dependency><groupId>org.springframework.boot</groupId><artifactId>{}</artifactId></dependency>"
               "</dependencies></project>")
        pr = Project({"pom.xml": "<project><groupId>g</groupId><artifactId>root</artifactId><version>1</version><packaging>pom</packaging>"
                                 "<modules><module>web</module><module>batch</module></modules></project>",
                      "web/pom.xml": mod.format("web", "spring-boot-starter-web"), "batch/pom.xml": mod.format("batch", "spring-boot-starter-batch"),
                      "web/src/main/java/a/App.java": self.APP, "web/src/main/java/a/dto/Dto.java": self.DTO,
                      "batch/src/main/java/b/App.java": self.APP.replace("package a;", "package b;")})
        changes, _ = sm.fix_jackson2_json(pr.root)
        self.assertTrue(pr.exists("web/src/main/java/a/Jackson2JsonConfiguration.java"))
        self.assertFalse(pr.exists("batch/src/main/java/b/Jackson2JsonConfiguration.java"))
        self.assertFalse(pr.exists("batch/src/main/resources/application.properties"))
        self.assertEqual(2, len(changes))
        pr.close()

    def test_stays_on_jackson2(self):
        pr = Project({"pom.xml": pom("<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-jackson2</artifactId></dependency>"),
                      "src/main/java/a/App.java": self.APP, "src/main/java/a/dto/Dto.java": self.DTO})
        self.assertEqual(([], []), sm.fix_jackson2_json(pr.root))
        self.assertFalse(pr.exists("src/main/java/a/Jackson2JsonConfiguration.java"))
        pr.close()


class QueryParameterTypesTest(unittest.TestCase):
    PRM = """
        package a;

        @Entity
        @NamedQuery(name = "Prm.byZeit", query = "select p from Prm p where p.zeit < :z")
        public class Prm {
            @Id private Long id;
            private Integer qty;
            private Short small;
            private BigDecimal amount;
            private LocalDate datum;
            private LocalDateTime zeit;
            private LocalTime uhr;
            private String code;
        }
        """
    HOLDER = "package a;\n\nimport java.util.Date;\n\npublic class Holder {\n    public Date getFrom() { return null; }\n}\n"
    DAO = """
        package a;

        import java.sql.Timestamp;
        import java.util.Calendar;
        import java.util.Date;

        public class PrmDao {
            private static final String BY_QTY = "select p from Prm p where p.qty = :q and p.id in :ids";
            private EntityManager em;

            List<Prm> byDatum(Date d) {
                return em.createQuery("select p from Prm p where p.datum = :d or (:d is null and p.datum is null)", Prm.class)
                        .setParameter("d", d)
                        .getResultList();
            }

            List<Prm> byFilter(Holder f, Calendar c) {
                TypedQuery<Prm> q = em.createQuery("select p from Prm p where p.datum >= :from and p.datum < :to", Prm.class);
                q.setParameter("from", f.getFrom());
                q.setParameter("to", c);
                return q.getResultList();
            }

            List<Prm> byQty(Long q, List<Integer> ids) {
                return em.createQuery(BY_QTY, Prm.class).setParameter("q", q).setParameter("ids", ids).getResultList();
            }

            List<?> other(Timestamp ts, long small, java.sql.Time t) {
                em.createQuery("select p from Prm p where p.small = :s").setParameter("s", small).getResultList();
                em.createQuery("select p from Prm p where p.amount > :a and p.id = :id").setParameter("a", 2).setParameter("id", 1);
                em.createQuery("select p from Prm p where p.uhr = ?1").setParameter(1, t);
                return em.createNamedQuery("Prm.byZeit", Prm.class).setParameter("z", ts).getResultList();
            }

            List<Prm> untouched(LocalDate d, Date x, String code) {
                em.createQuery("select p from Prm p where upper(p.code) = :c and p.datum = :d").setParameter("c", code).setParameter("d", d);
                return em.createQuery("select p from Prm p where p.datum = :x or p.zeit = :x", Prm.class).setParameter("x", x).getResultList();
            }
        }
        """
    REPO = """
        package a;

        import java.util.Collection;
        import java.util.Date;

        public interface PrmRepo extends JpaRepository<Prm, Long>, BaseRepo {
            List<Prm> findByDatum(Date d);

            /** Between two days. */
            @Override
            @Transactional(readOnly = true)
            List<Prm> findByDatumBetweenAndQtyOrderByIdDesc(Date from, Date to, Long qty);

            Page<Prm> findByZeitBefore(Date d, Pageable pageable);

            long countByIdIn(Collection<Integer> ids);

            List<Prm> findAllByDatum(Date d);

            List<Prm> findByCodeAndDatumIsNull(String code);

            @Query("select p from Prm p where p.datum = :d and p.qty = :q")
            List<Prm> qDatum(@Param("d") Date d, @Param("q") long q);

            @Query(value = "select p from Prm p where p.datum <= ?1", countQuery = "select count(p) from Prm p where p.datum <= ?1")
            Page<Prm> qPage(Date d, Pageable pageable);
        }
        """

    def project(self):
        return Project({"src/main/java/a/Prm.java": self.PRM, "src/main/java/a/Holder.java": self.HOLDER,
                        "src/main/java/a/PrmDao.java": self.DAO, "src/main/java/a/PrmRepo.java": self.REPO})

    def test_hibernate5(self):
        pr = self.project()
        changes, todo = sm.fix_query_parameter_types(pr.root, 5)
        self.assertEqual([], todo)
        dao, repo = pr["src/main/java/a/PrmDao.java"], pr["src/main/java/a/PrmRepo.java"]
        for x in ('.setParameter("d", d == null ? null : new java.sql.Date(d.getTime()).toLocalDate())',
                  'q.setParameter("from", java.util.Optional.ofNullable(f.getFrom()).map(v -> new java.sql.Date(v.getTime())'
                  '.toLocalDate()).orElse(null));',
                  'q.setParameter("to", c == null ? null : new java.sql.Date(c.getTimeInMillis()).toLocalDate());',
                  '.setParameter("q", q == null ? null : q.intValue()).setParameter("ids", ids == null ? null : '
                  'ids.stream().map(Integer::longValue).collect(java.util.stream.Collectors.toList()))',
                  '.setParameter("s", (short) small)', '.setParameter("a", java.math.BigDecimal.valueOf(2)).setParameter("id", 1L)',
                  '.setParameter(1, t == null ? null : t.toLocalTime())',
                  '.setParameter("z", ts == null ? null : ts.toLocalDateTime())',
                  '.setParameter("c", code).setParameter("d", d)', '.setParameter("x", x)'):
            self.assertIn(x, dao)
        for x in ("    default List<Prm> findByDatum(Date d) {\n"
                  "        return readAllByDatum(d == null ? null : new java.sql.Date(d.getTime()).toLocalDate());\n    }\n\n"
                  "    List<Prm> readAllByDatum(LocalDate d);",
                  "    /** Between two days. */\n    @Override\n    default List<Prm> findByDatumBetweenAndQtyOrderByIdDesc(Date from, "
                  "Date to, Long qty) {\n        return findAllByDatumBetweenAndQtyOrderByIdDesc(",
                  "    @Transactional(readOnly = true)\n    List<Prm> findAllByDatumBetweenAndQtyOrderByIdDesc(LocalDate from, "
                  "LocalDate to, Integer qty);",
                  "return findAllByZeitBefore(d == null ? null : new java.sql.Timestamp(d.getTime()).toLocalDateTime(), pageable);",
                  "    long countAllByIdIn(Collection<Long> ids);",
                  "    List<Prm> queryAllByDatum(LocalDate d);",
                  "    List<Prm> findByCodeAndDatumIsNull(String code);",
                  '@Query("select p from Prm p where p.datum = :#{#d == null ? null : new java.sql.Date(#d.getTime())'
                  '.toLocalDate()} and p.qty = :#{#q.intValue()}")',
                  '@Query(value = "select p from Prm p where p.datum <= ?#{[0] == null ? null : new java.sql.Date([0].getTime())'
                  '.toLocalDate()}", countQuery = "select count(p) from Prm p where p.datum <= ?#{[0] == null ? null : '
                  'new java.sql.Date([0].getTime()).toLocalDate()}")',
                  "import java.time.LocalDate;\nimport java.time.LocalDateTime;\nimport java.util.Collection;"):
            self.assertIn(x, repo)
        self.assertEqual(17, len(changes), changes)
        self.assertEqual(([], []), sm.fix_query_parameter_types(pr.root, 5))
        self.assertEqual(([], []), sm.fix_query_parameter_types(pr.root, 7))
        pr.close()

    def test_hibernate6_only_dates(self):
        pr = self.project()
        changes, _ = sm.fix_query_parameter_types(pr.root, 6)
        dao, repo = pr["src/main/java/a/PrmDao.java"], pr["src/main/java/a/PrmRepo.java"]
        for x in ('.setParameter("q", q).setParameter("ids", ids)', '.setParameter("s", small)',
                  '.setParameter("a", 2).setParameter("id", 1)', '.setParameter("z", ts == null ? null : ts.toLocalDateTime())'):
            self.assertIn(x, dao)
        self.assertIn("    long countByIdIn(Collection<Integer> ids);", repo)
        self.assertIn("List<Prm> findAllByDatumBetweenAndQtyOrderByIdDesc(LocalDate from, LocalDate to, Long qty);", repo)
        self.assertIn("p.qty = :q\")", repo)
        self.assertEqual(11, len(changes), changes)
        pr.close()

    def test_no_entities_or_unknown_types(self):
        pr = Project({"src/main/java/a/Dao.java": self.DAO})
        self.assertEqual(([], []), sm.fix_query_parameter_types(pr.root, 5))
        pr.close()
        pr = Project({"src/main/java/a/Prm.java": self.PRM, "src/main/java/a/Dao.java": """
            package a;

            class Dao {
                List<Prm> q(EntityManager em, Object o) {
                    return em.createQuery("select p from Prm p where p.datum = :d").setParameter("d", o).setParameter("e", compute()).getResultList();
                }
                List<Prm> r(EntityManager em, List<Date> ds) {
                    return em.createQuery("select p from Prm p where p.datum in :ds").setParameter("ds", ds).getResultList();
                }
            }
            """})
        self.assertEqual(([], []), sm.fix_query_parameter_types(pr.root, 5))
        pr.close()


class JpqlAvgTypesTest(unittest.TestCase):
    STAT = """
        package a;

        @Entity
        @NamedQuery(name = "Stat.avgAll", query = "select avg(s.qty) from Stat s")
        public class Stat {
            @Id private Long id;
            private Integer qty;
            private int count;
            private Long total;
            private Short small;
            private BigDecimal amount;
            private Double ratio;
            private String name;
            @ManyToOne private Stat parent;
        }
        """
    DAO = """
        package a;

        public class StatDao {
            private static final String AVG_QTY = "select avg(s.qty) from Stat s where s.name = :n";
            private static final String AVG_SQL = "select avg(s.qty) from Stat s";
            private static final String AVG_NATIVE = "select avg(s.qty) from Stat s";
            private EntityManager em;
            private JdbcTemplate jdbc;

            Integer a() { return (Integer) em.createQuery("select avg(s.qty) from Stat s").getSingleResult(); }
            Long b() { return em.createQuery("select avg(s.total) from Stat s where s.parent.qty > 1", Long.class).getSingleResult(); }
            Double c() { return em.createQuery("select avg(s.qty) from Stat s", Double.class).getSingleResult(); }
            List<?> d() { return em.createQuery("select s.name, avg(s.small), avg(s.amount), avg(s.ratio), avg(s.count) from Stat s group by s.name").getResultList(); }
            List<StatDto> e() {
                return em.createQuery("select new a.StatDto(s.name, avg(s.qty)) from Stat s "
                        + "group by s.name having avg(s.qty) > 2", StatDto.class).getResultList();
            }
            Object f() { return em.createQuery(AVG_QTY).setParameter("n", "x").getSingleResult(); }
            Object g() { return jdbc.queryForObject(AVG_SQL, Integer.class); }
            Object h() { return em.createNativeQuery(AVG_NATIVE).getSingleResult(); }
            Object i() { return em.createQuery("select cast(avg(s.qty) as integer) from Stat s").getSingleResult(); }
            Object j() { return em.createQuery("select s from Stat s where s.qty > (select avg(x.qty) from Stat x)").getResultList(); }
            Object k() { return em.createQuery("select avg(s.parent.qty) from Stat s").getSingleResult(); }
        }
        """
    REPO = """
        package a;

        public interface StatRepository extends JpaRepository<Stat, Long> {
            @Query("select avg(s.qty) from Stat s")
            Integer avgInt();
            @Query("select avg(s.qty) from Stat s")
            Optional<Long> avgOpt();
            @Query("select avg(s.qty) from Stat s group by s.name")
            List<Integer> avgList();
            @Query("select avg(s.qty) from Stat s")
            Double avgDouble();
            @Query("select s.name as name, avg(s.qty) as avg from Stat s group by s.name")
            List<NameAvg> view();
            @Query(value = "select avg(qty) from stat", nativeQuery = true)
            Integer nat();
        }
        """
    ORM = ('<entity-mappings>\n  <named-query name="Stat.avgXml">\n    <query><![CDATA[select avg(s.qty) from Stat s '
           'where s.qty < 10]]></query>\n  </named-query>\n</entity-mappings>\n')

    def project(self, db2=False):
        files = {"src/main/java/a/Stat.java": self.STAT, "src/main/java/a/StatDao.java": self.DAO,
                 "src/main/java/a/StatRepository.java": self.REPO, "src/main/resources/META-INF/orm.xml": self.ORM}
        if db2:
            files["src/main/resources/application.properties"] = "spring.datasource.url=jdbc:db2://db:50000/app\n"
        return Project(files)

    def test_casts_where_the_result_is_read(self):
        pr = self.project()
        changes, todo = sm.fix_jpql_avg_types(pr.root)
        dao, repo = pr["src/main/java/a/StatDao.java"], pr["src/main/java/a/StatRepository.java"]
        self.assertIn('(Integer) em.createQuery("select cast(avg(s.qty) as integer) from Stat s")', dao)
        self.assertIn('"select cast(avg(s.total) as long) from Stat s where s.parent.qty > 1", Long.class', dao)
        self.assertIn('"select avg(s.qty) from Stat s", Double.class', dao)                 # Hibernate's Double is wanted
        self.assertIn('"select s.name, cast(avg(s.small) as short), sum(s.amount * 1.0000000000BD) / nullif(count(s.amount), 0), avg(s.ratio), '
                      'cast(avg(s.count) as integer) from Stat s group by s.name"', dao)
        self.assertIn('"select new a.StatDto(s.name, cast(avg(s.qty) as integer)) from Stat s "\n'
                      '                + "group by s.name having avg(s.qty) > 2"', dao)  # comparisons: DB2 only
        self.assertIn('AVG_QTY = "select cast(avg(s.qty) as integer) from Stat s where s.name = :n"', dao)
        self.assertIn('AVG_SQL = "select avg(s.qty) from Stat s"', dao)                     # not a JPQL query
        self.assertIn('AVG_NATIVE = "select avg(s.qty) from Stat s"', dao)
        self.assertIn('"select cast(avg(s.qty) as integer) from Stat s").getSingleResult(); }\n    Object j', dao)
        self.assertIn('"select s from Stat s where s.qty > (select avg(x.qty) from Stat x)"', dao)
        self.assertIn('"select cast(avg(s.parent.qty) as integer) from Stat s"', dao)
        self.assertIn('query = "select cast(avg(s.qty) as integer) from Stat s")', pr["src/main/java/a/Stat.java"])
        # Spring Data converts a Double to the declared whole-number type itself (cutting the fraction off, as OpenJPA)
        self.assertIn('@Query("select avg(s.qty) from Stat s")\n    Integer avgInt();', repo)
        self.assertIn('@Query("select avg(s.qty) from Stat s")\n    Optional<Long> avgOpt();', repo)
        self.assertIn('@Query("select avg(s.qty) from Stat s group by s.name")\n    List<Integer> avgList();', repo)
        self.assertIn('@Query("select cast(avg(s.qty) as integer) from Stat s")\n    Double avgDouble();', repo)
        self.assertIn('"select s.name as name, cast(avg(s.qty) as integer) as avg from Stat s group by s.name"', repo)
        self.assertIn('"select avg(qty) from stat", nativeQuery = true', repo)
        self.assertIn("<![CDATA[select cast(avg(s.qty) as integer) from Stat s where s.qty < 10]]>",
                      pr["src/main/resources/META-INF/orm.xml"])
        self.assertEqual(len(changes), 10, changes)
        self.assertEqual(todo, [])
        self.assertTrue(all("Hibernate returns a Double" in c for c in changes), changes)
        before = {f: pr[f] for f in ("src/main/java/a/StatDao.java", "src/main/java/a/StatRepository.java")}
        self.assertEqual(sm.fix_jpql_avg_types(pr.root), ([], []))                         # idempotent
        self.assertEqual(before, {f: pr[f] for f in before})
        pr.close()

    def test_db2_comparisons(self):
        pr = self.project(db2=True)
        changes, _ = sm.fix_jpql_avg_types(pr.root)
        dao = pr["src/main/java/a/StatDao.java"]
        self.assertIn('"group by s.name having cast(avg(s.qty) as integer) > 2"', dao)
        self.assertIn('"select s from Stat s where s.qty > (select cast(avg(x.qty) as integer) from Stat x)"', dao)
        self.assertEqual(len(changes), 11, changes)
        self.assertTrue(any("in a comparison - on DB2" in c for c in changes), changes)
        pr.close()



class FetchJoinTest(unittest.TestCase):
    PA = """
        package a;

        import java.util.List;
        import javax.persistence.*;

        @Entity
        @NamedQuery(name = "Pa.withChildren", query = "select p from Pa p left join fetch p.chs where p.name = :n")
        public class Pa {
            @Id private Long id;
            private String name;
            @OneToMany(mappedBy = "pa") private List<Ch> chs;
            @ManyToOne private Owner owner;
        }
        """
    CH = """
        package a;

        import javax.persistence.*;

        @Entity
        public class Ch {
            @Id private Long id;
            private String name;
            @ManyToOne private Pa pa;
        }
        """
    OWNER = """
        package a;

        import javax.persistence.*;

        @Entity
        public class Owner {
            @Id private Long id;
            private String name;
        }
        """
    PAIR = """
        package a;

        import javax.persistence.*;

        @Entity
        public class Pair {
            @EmbeddedId private PairId id;
            @ManyToOne private Pa pa;
        }
        """
    REPO = """
        package a;

        import java.util.List;
        import org.springframework.data.domain.Page;
        import org.springframework.data.domain.Pageable;
        import org.springframework.data.jpa.repository.JpaRepository;
        import org.springframework.data.jpa.repository.Query;
        import org.springframework.data.jpa.repository.QueryHints;
        import javax.persistence.QueryHint;

        public interface PaRepository extends JpaRepository<Pa, Long> {
            @Query("select p from Pa p left join fetch p.chs order by p.name")
            Page<Pa> page(Pageable pageable);

            @Query(value = "select p from Pa p left join fetch p.chs c where c.name = ?1", countQuery = "select count(p) from Pa p left join fetch p.chs")
            Page<Pa> pageCounted(String name, Pageable pageable);

            @Query("select p from Pa p left join fetch p.chs c where c.name like ?1 order by c.name")
            Page<Pa> pageByChild(String name, Pageable pageable);

            @Query("select count(p) from Pa p left join fetch p.chs")
            long countAll();

            @Query("select p from Pa p join fetch p.chs where p.name = ?1")
            List<Pa> byName(String name);

            @QueryHints({@QueryHint(name = "org.hibernate.readOnly", value = "true")})
            @Query("select p from Pa p join fetch p.chs")
            List<Pa> readOnly();

            @Query("select p from Pa p join fetch p.owner")
            List<Pa> withOwner();

            @Query("select distinct p from Pa p join fetch p.chs")
            List<Pa> distinctAlready();

            @Query(value = "select * from pa p join ch c on c.pa_id = p.id", nativeQuery = true)
            List<Pa> nat();
        }
        """
    DAO = """
        package a;

        import java.util.List;
        import javax.persistence.EntityManager;
        import javax.persistence.TypedQuery;

        public class PaDao {
            private static final String ALL = "select p from Pa p join fetch p.chs";
            private EntityManager em;

            List<Pa> a() { return em.createQuery("select p from Pa p join fetch p.chs order by p.name", Pa.class).getResultList(); }
            Object b() { return em.createQuery("select count(p) from Pa p join fetch p.chs where p.name = :n").setParameter("n", "x").getSingleResult(); }
            List<?> c() { return em.createQuery("select c.name, c.pa.name from Ch c left join fetch c.pa").getResultList(); }
            Object d() { return em.createQuery("select count(c) from Pa p join fetch p.chs c").getSingleResult(); }
            List<Pa> e(int first) { return em.createQuery("select p from Pa p left join fetch p.chs", Pa.class).setFirstResult(first).setMaxResults(10).getResultList(); }
            List<Pa> f() {
                TypedQuery<Pa> q = em.createQuery("select p from Pa p left join fetch p.chs where p.id > 0", Pa.class);
                q.setMaxResults(5);
                return q.getResultList();
            }
            List<Pa> g() { return em.createNamedQuery("Pa.withChildren", Pa.class).setParameter("n", "x").setMaxResults(3).getResultList(); }
            List<Pa> h() { return em.createQuery(ALL, Pa.class).getResultList(); }
            int i() { return em.createQuery("update Ch c set c.name = 'x' where c.pa.name = :n and c.name <> 'y'").setParameter("n", "p").executeUpdate(); }
            int j() { return em.createQuery("delete from Ch c where c.pa.owner.name = ?1").setParameter(1, "o").executeUpdate(); }
            int k() { return em.createQuery("delete from Ch c where c.pa.id = ?1").setParameter(1, 1L).executeUpdate(); }
            int l() { return em.createQuery("delete from Pair x where x.pa.name = ?1").setParameter(1, "p").executeUpdate(); }
            int m() { return em.createQuery("update Ch c set c.name = 'x'").executeUpdate(); }
        }
        """
    ORM = ('<entity-mappings>\n'
           '  <named-query name="Pa.xmlAll">\n    <query>select p from Pa p join fetch p.chs</query>\n  </named-query>\n'
           '  <named-query name="Ch.xmlDelete">\n    <query><![CDATA[delete from Ch c where c.pa.name = :n]]></query>\n'
           '  </named-query>\n'
           '  <named-query name="Pa.xmlCount">\n    <query>select count(p) from Pa p left join fetch p.chs</query>\n'
           '  </named-query>\n</entity-mappings>\n')

    def project(self):
        return Project({"src/main/java/a/Pa.java": self.PA, "src/main/java/a/Ch.java": self.CH,
                        "src/main/java/a/Owner.java": self.OWNER, "src/main/java/a/Pair.java": self.PAIR,
                        "src/main/java/a/PaRepository.java": self.REPO, "src/main/java/a/PaDao.java": self.DAO,
                        "src/main/resources/META-INF/orm.xml": self.ORM})

    def files(self, pr):
        return {f: pr[f] for f in ("src/main/java/a/Pa.java", "src/main/java/a/PaRepository.java",
                                   "src/main/java/a/PaDao.java", "src/main/resources/META-INF/orm.xml")}

    def test_fetch_join_without_its_owner(self):
        pr = self.project()
        changes, todo = sm.fix_fetch_joins(pr.root, count_queries=True)
        repo, dao, orm = pr["src/main/java/a/PaRepository.java"], pr["src/main/java/a/PaDao.java"], pr["src/main/resources/META-INF/orm.xml"]
        # OpenJPA left the fetch join out of the SQL: the whole join goes
        self.assertIn('@Query("select count(p) from Pa p")\n    long countAll();', repo)
        self.assertIn('"select count(p) from Pa p where p.name = :n"', dao)
        self.assertIn('"select c.name, c.pa.name from Ch c"', dao)
        self.assertIn('"select count(c) from Pa p join p.chs c"', dao)           # its alias is used: only fetch goes
        self.assertIn("<query>select count(p) from Pa p</query>", orm)
        self.assertIn('countQuery = "select count(p) from Pa p")\n    Page<Pa> pageCounted', repo)
        # Spring Data 2.7 derives the count of a Page query with its fetch joins: OpenJPA's count instead
        self.assertIn('@Query(value = "select p from Pa p left join fetch p.chs order by p.name", '
                      'countQuery = "select count(p) from Pa p")\n    Page<Pa> page(', repo)
        self.assertIn('@Query(value = "select p from Pa p left join fetch p.chs c where c.name like ?1 order by c.name", '
                      'countQuery = "select count(distinct p) from Pa p left join p.chs c where c.name like ?1")', repo)
        self.assertIn('"select p from Pa p join fetch p.chs order by p.name", Pa.class', dao)   # selected: kept
        self.assertIn('@Query("select p from Pa p join fetch p.owner")', repo)
        self.assertEqual(len(changes), 8, changes)
        self.assertEqual(todo, [])
        before = self.files(pr)
        self.assertEqual(sm.fix_fetch_joins(pr.root, count_queries=True), ([], []))       # idempotent
        self.assertEqual(before, self.files(pr))
        pr.close()

    def test_count_query_only_for_spring_data_2(self):
        pr = self.project()
        changes, _ = sm.fix_fetch_joins(pr.root)
        self.assertIn('@Query("select p from Pa p left join fetch p.chs order by p.name")\n    Page<Pa> page(',
                      pr["src/main/java/a/PaRepository.java"])
        self.assertEqual(len(changes), 6, changes)
        pr.close()

    def test_collection_fetch_once_per_entity_on_hibernate5(self):
        pr = self.project()
        sm.fix_fetch_joins(pr.root, count_queries=True)
        after_a = self.files(pr)
        changes, todo = sm.fix_fetch_join_duplicates(pr.root)
        repo, dao, orm, pa = (pr["src/main/java/a/PaRepository.java"], pr["src/main/java/a/PaDao.java"],
                              pr["src/main/resources/META-INF/orm.xml"], pr["src/main/java/a/Pa.java"])
        hint = '@QueryHint(name = "hibernate.query.passDistinctThrough", value = "false")'
        self.assertIn(f'@QueryHints({hint})\n    @Query(value = "select distinct p from Pa p left join fetch p.chs order by p.name"', repo)
        self.assertIn(f'@QueryHints({hint})\n    @Query("select distinct p from Pa p join fetch p.chs where p.name = ?1")', repo)
        self.assertIn('@QueryHints({@QueryHint(name = "org.hibernate.readOnly", value = "true"), ' + hint + '})\n'
                      '    @Query("select distinct p from Pa p join fetch p.chs")\n    List<Pa> readOnly', repo)
        self.assertIn('@Query("select p from Pa p join fetch p.owner")', repo)              # to-one: one row per p
        self.assertIn('@Query("select distinct p from Pa p join fetch p.chs")\n    List<Pa> distinctAlready', repo)
        self.assertIn('"select distinct p from Pa p join fetch p.chs order by p.name", Pa.class)'
                      '.setHint("hibernate.query.passDistinctThrough", false).getResultList()', dao)
        self.assertIn('TypedQuery<Pa> q = em.createQuery("select distinct p from Pa p left join fetch p.chs where p.id > 0", '
                      'Pa.class).setHint("hibernate.query.passDistinctThrough", false);', dao)
        self.assertIn('query = "select distinct p from Pa p left join fetch p.chs where p.name = :n", hints = ' + hint + ')', pa)
        self.assertIn('<query>select distinct p from Pa p join fetch p.chs</query>\n'
                      '    <hint name="hibernate.query.passDistinctThrough" value="false"/>\n  </named-query>', orm)
        self.assertEqual(len(changes), 11, changes)
        self.assertEqual(len(todo), 1, todo)
        self.assertIn("ALL fetches a collection", todo[0])
        before = self.files(pr)
        self.assertEqual(sm.fix_fetch_join_duplicates(pr.root)[0], [])                         # idempotent
        self.assertEqual(before, self.files(pr))
        # Hibernate 6 returns each entity once by itself: distinct and hint go again
        changes, _ = sm.fix_fetch_join_distinct(pr.root)
        self.assertEqual(len(changes), 11, changes)
        self.assertEqual(after_a, self.files(pr))
        pr.close()

    def test_paged_collection_fetch_on_hibernate74(self):
        pr = self.project()
        sm.fix_fetch_joins(pr.root)
        changes, _ = sm.fix_paged_fetch_plan_cache(pr.root)
        repo, dao = pr["src/main/java/a/PaRepository.java"], pr["src/main/java/a/PaDao.java"]
        hint = '@QueryHint(name = "hibernate.query.plan.cacheable", value = "false")'
        self.assertIn(f'@QueryHints({hint})\n    @Query("select p from Pa p left join fetch p.chs order by p.name")\n'
                      '    Page<Pa> page(', repo)
        self.assertIn(f'@QueryHints({hint})\n    @Query("select p from Pa p left join fetch p.chs c where c.name like ?1', repo)
        self.assertIn('@Query("select p from Pa p join fetch p.chs where p.name = ?1")\n    List<Pa> byName', repo)
        self.assertIn('"select p from Pa p left join fetch p.chs", Pa.class).setHint("hibernate.query.plan.cacheable", false)'
                      '.setFirstResult(first)', dao)
        self.assertIn('"select p from Pa p left join fetch p.chs where p.id > 0", Pa.class).setHint('
                      '"hibernate.query.plan.cacheable", false);', dao)
        self.assertIn('em.createNamedQuery("Pa.withChildren", Pa.class).setHint("hibernate.query.plan.cacheable", false)', dao)
        self.assertIn('"select p from Pa p join fetch p.chs order by p.name", Pa.class).getResultList()', dao)  # not paged
        self.assertEqual(len(changes), 6, changes)
        before = self.files(pr)
        self.assertEqual(sm.fix_paged_fetch_plan_cache(pr.root), ([], []))                     # idempotent
        self.assertEqual(before, self.files(pr))
        pr.close()

    def test_bulk_statements_through_associations(self):
        pr = self.project()
        changes, todo = sm.fix_bulk_implicit_joins(pr.root)
        dao, orm = pr["src/main/java/a/PaDao.java"], pr["src/main/resources/META-INF/orm.xml"]
        self.assertIn('"update Ch c set c.name = \'x\' where c.id in (select c2.id from Ch c2 where c2.pa.name = :n and '
                      'c2.name <> \'y\')"', dao)
        self.assertIn('"delete from Ch c where c.id in (select c2.id from Ch c2 where c2.pa.owner.name = ?1)"', dao)
        self.assertIn('"delete from Ch c where c.pa.id = ?1"', dao)                     # the foreign key: no join
        self.assertIn('"update Ch c set c.name = \'x\'"', dao)
        self.assertIn("<![CDATA[delete from Ch c where c.id in (select c2.id from Ch c2 where c2.pa.name = :n)]]>", orm)
        self.assertEqual(len(changes), 3, changes)
        self.assertEqual(len(todo), 1, todo)
        self.assertIn("x.pa.name", todo[0])                                             # @EmbeddedId
        before = self.files(pr)
        self.assertEqual(sm.fix_bulk_implicit_joins(pr.root)[0], [])                    # idempotent
        self.assertEqual(before, self.files(pr))
        pr.close()

    def test_hibernate5_distinct_hint_constants(self):
        repo = """
            package a;

            import java.util.List;
            import javax.persistence.QueryHint;
            import org.hibernate.jpa.QueryHints;
            import org.springframework.data.jpa.repository.Query;

            public interface PaRepository extends org.springframework.data.jpa.repository.JpaRepository<Pa, Long> {
                @org.springframework.data.jpa.repository.QueryHints(@QueryHint(name = QueryHints.HINT_PASS_DISTINCT_THROUGH, value = "false"))
                @Query("select distinct p from Pa p left join fetch p.chs")
                List<Pa> all();
            }
            """
        dao = """
            package a;

            import java.util.List;
            import javax.persistence.EntityManager;
            import javax.persistence.TypedQuery;
            import org.hibernate.jpa.QueryHints;

            public class PaDao {
                private EntityManager em;

                List<Pa> a() {
                    return em.createQuery("select distinct p from Pa p join fetch p.chs", Pa.class).setHint(QueryHints.HINT_PASS_DISTINCT_THROUGH, false).getResultList();
                }
                List<Pa> b() {
                    TypedQuery<Pa> q = em.createQuery("select distinct p from Pa p join p.chs c where c.name = 'x'", Pa.class);
                    q.setHint(QueryHints.HINT_PASS_DISTINCT_THROUGH, false);
                    return q.setHint(QueryHints.HINT_FETCH_SIZE, 50).setHint(org.hibernate.annotations.QueryHints.PASS_DISTINCT_THROUGH, Boolean.FALSE).getResultList();
                }
            }
            """
        pr = Project({"src/main/java/a/Pa.java": self.PA, "src/main/java/a/Ch.java": self.CH,
                      "src/main/java/a/Owner.java": self.OWNER, "src/main/java/a/PaRepository.java": repo,
                      "src/main/java/a/PaDao.java": dao})
        changes, todo = sm.fix_fetch_join_distinct(pr.root)
        r, d = pr["src/main/java/a/PaRepository.java"], pr["src/main/java/a/PaDao.java"]
        self.assertIn('{\n    @Query("select p from Pa p left join fetch p.chs")\n    List<Pa> all();', r)
        self.assertNotIn("QueryHint", r)
        self.assertIn('em.createQuery("select p from Pa p join fetch p.chs", Pa.class).getResultList();', d)
        # not a fetch join: DISTINCT stays (Hibernate 6 sends it, as the query says), the constants go
        self.assertIn('Pa.class);\n        return q.setHint(QueryHints.HINT_FETCH_SIZE, 50).getResultList();', d)
        self.assertIn("import org.hibernate.jpa.QueryHints;", d)                    # HINT_FETCH_SIZE still uses it
        self.assertEqual(len(changes), 3, changes)
        self.assertEqual(todo, [])
        model = sm.EntityModel(pr.root)                                             # fetched columns are selected
        self.assertEqual(sm._distinct_order_by_fix("select distinct p from Pa p left join fetch p.chs c order by c.name",
                                                   model), (None, None))
        pr.close()

class NativeQueryValuesTest(unittest.TestCase):
    DAO = """
        package a;

        import java.util.List;
        import javax.persistence.EntityManager;
        import javax.persistence.Query;

        public class Dao {
            EntityManager em;
            List<Row> rows() {
                List<Object[]> l = em.createNativeQuery("select A, B, C, G from NQ").getResultList();
                String[] parts = "a,b".split(",");
                String p = (String) parts[0];
                return l.stream().map(r -> new Row((Integer) r[0], (int) r[1], (Long) r[2], (String) r[3])).collect(toList());
            }
            Integer count() {
                Integer a = (Integer) em.createNativeQuery("select count(*) from NQ").getSingleResult();
                Query q = em.createNativeQuery("select G from NQ where A = ?1");
                String g = (String) q.setParameter(1, a).getSingleResult();
                Long j = (Long) em.createQuery("select count(x) from X x").getSingleResult();
                return (Integer) other(a).toString().length();
            }
        }
        """
    REPO = """
        package a;

        public interface StatsRepository extends JpaRepository<X, Long> {
            @Query(value = "select A, G from NQ", nativeQuery = true)
            List<Object[]> stats();
            @Query("select x from X x")
            List<Object[]> jpql();
        }
        """
    SERVICE = """
        package a;

        public class StatsService {
            StatsRepository repo;
            void run() {
                for (Object[] row : repo.stats()) {
                    use((String) row[1]);
                }
            }
        }
        """

    def test_casts(self):
        new, n = sm._rewrite_native_casts(textwrap.dedent(self.DAO), set())
        self.assertEqual(6, n)
        for part in ("new Row((r[0] == null ? null : ((Number) r[0]).intValue()), ((Number) r[1]).intValue(), "
                     "(r[2] == null ? null : ((Number) r[2]).longValue()), Objects.toString(r[3], null))",
                     'Integer a = Optional.ofNullable(em.createNativeQuery("select count(*) from NQ").getSingleResult())'
                     '.map(Number.class::cast).map(Number::intValue).orElse(null);',
                     "String g = Objects.toString(q.setParameter(1, a).getSingleResult(), null);",
                     "String p = (String) parts[0];",                                   # a String[]: no native value
                     'Long j = (Long) em.createQuery("select count(x) from X x").getSingleResult();',   # JPQL: Long as before
                     "import java.util.Objects;", "import java.util.Optional;"):
            self.assertIn(part, new)
        self.assertEqual(0, sm._rewrite_native_casts(new, set())[1])

    def test_repository_methods(self):
        pr = Project({"src/main/java/a/StatsRepository.java": self.REPO, "src/main/java/a/StatsService.java": self.SERVICE})
        self.assertEqual({"stats"}, sm._native_repository_methods(pr.root))
        changes, _ = sm.fix_native_result_casts(pr.root)
        self.assertEqual(1, len(changes))
        self.assertIn("use(Objects.toString(row[1], null));", pr["src/main/java/a/StatsService.java"])
        pr.close()

    def test_distinct_order_by(self):
        pr = Project({"src/main/java/a/Repo.java": """
            package a;

            public interface Repo {
                @Query("select distinct p.name from Prb p order by p.id")
                List<String> names();
                @Query("select distinct p from Prb p join p.owner o order by o.name desc")
                List<Prb> byOwner();
                @Query("select distinct p from Prb p order by p.name")
                List<Prb> ok1();
                @Query("select distinct p.name, p.id from Prb p order by p.id asc")
                List<Object[]> ok2();
                @Query("select distinct new a.Dto(p.name, p.id) from Prb p order by p.id")
                List<Dto> ok3();
                @Query("select distinct p.name as n from Prb p order by n")
                List<String> ok4();
                @Query(value = "select distinct NAME from PRB order by ID", nativeQuery = true)
                List<String> nativeOne();
            }
            """})
        todo = sm.check_distinct_order_by(pr.root)
        self.assertEqual(2, len(todo), todo)
        self.assertTrue(todo[0].startswith("src/main/java/a/Repo.java:4: JPQL `select distinct ... order by p.id`"), todo[0])
        self.assertIn("order by o.name`", todo[1])
        pr.close()

    def test_distinct_order_by_rewrite(self):
        prb = """
            package a;

            @Entity
            public class Prb {
                @Id private Long id;
                private String name;
                @ManyToOne private Owner owner;
                @OneToMany(mappedBy = "prb") private List<Child> children;
            }
            """
        owner = "package a;\n\n@Entity\npublic class Owner { @Id private Long id; private String name; }\n"
        child = "package a;\n\n@Entity\npublic class Child { @Id private Long id; private String name; @ManyToOne private Prb prb; }\n"
        pr = Project({"src/main/java/a/Prb.java": prb, "src/main/java/a/Owner.java": owner, "src/main/java/a/Child.java": child,
                      "src/main/java/a/Repo.java": """
            package a;

            public interface Repo {
                @Query("select distinct p.name from Prb p order by p.id")
                List<String> names();
                @Query("select distinct p from Prb p join p.owner o order by o.name desc")
                List<Prb> byOwner();
                @Query("select distinct p from Prb p join p.children c order by c.name")
                List<Prb> byChild();
                @Query(value = "select distinct p.name as n from Prb p order by p.id", countQuery = "select count(distinct p.name) from Prb p")
                Page<String> page(Pageable p);
                @Query("select distinct new a.Dto(p.name) from Prb p order by p.id desc")
                List<Dto> dtos();
                @Query("select distinct p.name, count(p) from Prb p group by p.name order by p.id")
                List<Object[]> counted();
                @Query("select distinct p.name from Prb p where p.name like :x order by p.id desc")
                Page<String> paged(@Param("x") String x, Pageable pageable);
                @Query("select distinct c.name from Prb p join p.children c order by p.id, c.id desc")
                List<String> childNames();
                @Query("select distinct p.name, p.id from Prb p order by p.owner.name")
                Page<Object[]> pairs(Pageable pageable);
            }
            """, "src/main/java/a/Dao.java": """
            package a;

            class Dao {
                List<String> q(EntityManager em) {
                    return em.createQuery("select distinct p.name "
                            + "from Prb p where p.id > :id "
                            + "order by p.owner.name", String.class).getResultList();
                }
            }
            """})
        changes, todo = sm.fix_distinct_order_by(pr.root)
        self.assertEqual((8, 3), (len(changes), len(todo)), (changes, todo))
        repo = pr["src/main/java/a/Repo.java"]
        for q in ('@Query("select p.name from Prb p group by p.name order by min(p.id)")',
                  '@Query("select p from Prb p join p.owner o order by o.name desc")',
                  '@Query("select distinct p from Prb p join p.children c order by c.name")',
                  '@Query(value = "select p.name as n from Prb p group by p.name order by min(p.id)", countQuery = '
                  '"select count(distinct p.name) from Prb p")',
                  '@Query("select new a.Dto(p.name) from Prb p group by p.name order by max(p.id) desc")',
                  '@Query("select distinct p.name, count(p) from Prb p group by p.name order by p.id")',
                  '@Query(value = "select p.name from Prb p where p.name like :x group by p.name order by max(p.id) desc", '
                  'countQuery = "select count(distinct p.name) from Prb p where p.name like :x")',
                  '@Query("select c.name from Prb p join p.children c group by c.name order by min(p.id), max(c.id) desc")',
                  '@Query("select p.name, p.id from Prb p group by p.name, p.id order by min(p.owner.name)")'):
            self.assertIn(q, repo)
        self.assertIn('createQuery("select p.name "\n                + "from Prb p where p.id > :id "\n'
                      '                + "group by p.name order by min(p.owner.name)", String.class)', pr["src/main/java/a/Dao.java"])
        self.assertEqual(["src/main/java/a/Repo.java:8", "src/main/java/a/Repo.java:14", "src/main/java/a/Repo.java:20"],
                         [x.split(": ")[0] for x in todo])
        self.assertIn("give it a countQuery", todo[2])
        self.assertIn("values that tie on the first sort key", next(c for c in changes if ":18:" in c))
        self.assertIn("countQuery `select count(distinct p.name) from Prb p where p.name like :x`",
                      next(c for c in changes if ":16:" in c))
        todo = [x for x in todo if "countQuery" not in x]
        self.assertEqual(([], todo), sm.fix_distinct_order_by(pr.root))
        pr.close()

    def test_native_datetime_setting(self):
        entity = "package a;\n\n@Entity\npublic class X { @Id Long id; }\n"
        pr = Project({"src/main/java/a/X.java": entity, "src/main/java/a/Dao.java": self.DAO,
                      "src/test/resources/hibernate.properties": "hibernate.show_sql=true\n"})
        changes, _ = sm.fix_native_datetime_types(pr.root)
        self.assertEqual(2, len(changes))
        self.assertIn("hibernate.query.native.prefer_jdbc_datetime_types=true", pr["src/main/resources/hibernate.properties"])
        self.assertIn("hibernate.show_sql=true\n\n# spring-migrate:", pr["src/test/resources/hibernate.properties"])
        (pr.root / "src/main/resources/hibernate.properties").write_text("")      # removed on purpose: stays removed
        self.assertEqual(([], []), sm.fix_native_datetime_types(pr.root))
        pr.close()
        pr = Project({"src/main/java/a/X.java": entity})                        # no native queries: nothing to keep
        self.assertEqual(([], []), sm.fix_native_datetime_types(pr.root))
        pr.close()


class EntityJsonTest(unittest.TestCase):
    APP = """
        package a;

        @SpringBootApplication
        public class App {}
        """
    PARENT = """
        package a.model;

        @Entity
        public class Parent {
            @Id private Long id;
            @OneToMany(mappedBy = "parent") private List<Child> children;
            @ManyToOne(fetch = FetchType.LAZY) private Owner owner;
            @ManyToOne private Owner admin;
            public List<Child> getChildren() { return children; }
            public Owner getOwner() { return owner; }
            public Owner getAdmin() { return admin; }
        }
        """
    CONTROLLER = """
        package a.web;

        import a.model.Parent;
        import java.util.Objects;
        import java.util.Optional;

        @RestController
        public class ParentController {
            public String count(long id) {
                Parent p = svc.find(id);
                if (p.getOwner() != null && p.getAdmin() != null) {
                    log(p.getOwner().getName());
                }
                String o = Optional.ofNullable(p.getOwner()).map(Owner::getName).orElse(null);
                return p.getChildren() == null ? "-" : null == p.getChildren() ? "x" : Objects.isNull(p.getChildren()) ? "y" : "z";
            }
        }
        """

    def project(self, props="server.port=8080\n", extra=None):
        files = {"pom.xml": pom(), "src/main/java/a/App.java": self.APP, "src/main/java/a/model/Parent.java": self.PARENT,
                 "src/main/java/a/web/ParentController.java": self.CONTROLLER,
                 "src/main/resources/application.properties": props}
        files.update(extra or {})
        return Project(files)

    def test_stages(self):
        pr = self.project(extra={"src/main/resources/templates/parent.html":
                                 '<p th:text="${parent.owner?.name}">x</p>\n<ul th:object="${parent}"><li th:each="c : *{children}"></li></ul>\n'})
        changes, todo = sm.fix_entity_json(pr.root, 5, from_openjpa=True)
        self.assertEqual(3, len(changes), changes)
        java = pr["src/main/java/a/HibernateJsonConfiguration.java"]
        for part in ("import com.fasterxml.jackson.datatype.hibernate5.Hibernate5Module;", "@Configuration(proxyBeanMethods = false)",
                     "module.disable(Hibernate5Module.Feature.USE_TRANSIENT_ANNOTATION);"):
            self.assertIn(part, java)
        self.assertIn("<artifactId>jackson-datatype-hibernate5</artifactId>", pr["pom.xml"])
        self.assertIn("spring.jpa.open-in-view=false", pr["src/main/resources/application.properties"])
        web = pr["src/main/java/a/web/ParentController.java"]
        for part in ("if ((p.getOwner() != null && Hibernate.isInitialized(p.getOwner())) && p.getAdmin() != null)",
                     "Optional.ofNullable(p.getOwner()).filter(Hibernate::isInitialized).map(",
                     'return (p.getChildren() == null || !Hibernate.isInitialized(p.getChildren())) ? "-" : '
                     '(p.getChildren() == null || !Hibernate.isInitialized(p.getChildren())) ? "x" : '
                     '(p.getChildren() == null || !Hibernate.isInitialized(p.getChildren())) ? "y" : "z";',
                     "import org.hibernate.Hibernate;"):
            self.assertIn(part, web)
        self.assertEqual(1, len(todo), todo)
        self.assertTrue(todo[0].startswith("src/main/resources/templates/parent.html:1: the view reads `${parent.owner?.name}` - "
                                           "owner is a lazy association (also children), more on line 2: "), todo[0])
        self.assertEqual([], sm.fix_entity_json(pr.root, 5, from_openjpa=True)[0])        # idempotent
        changes, _ = sm.fix_entity_json(pr.root, 6, from_openjpa=True)                     # Boot 3.5
        self.assertEqual(2, len(changes), changes)
        self.assertIn("<artifactId>jackson-datatype-hibernate6</artifactId>", pr["pom.xml"])
        self.assertIn("module.disable(Hibernate6Module.Feature.USE_TRANSIENT_ANNOTATION);", pr["src/main/java/a/HibernateJsonConfiguration.java"])
        sm.fix_entity_json(pr.root, 7, from_openjpa=True)                                  # Boot 4: Jackson 3
        java = pr["src/main/java/a/HibernateJsonConfiguration.java"]
        self.assertIn("<groupId>tools.jackson.datatype</groupId>\n      <artifactId>jackson-datatype-hibernate7</artifactId>", pr["pom.xml"])
        self.assertLess(java.index("import org.springframework.context.annotation.Configuration;"),
                        java.index("import tools.jackson.datatype.hibernate7.Hibernate7Module;"))
        self.assertNotIn("Hibernate6", java)
        self.assertEqual(1, pr["src/main/java/a/web/ParentController.java"].count("Hibernate::isInitialized"))
        (pr.root / "src/main/java/a/HibernateJsonConfiguration.java").unlink()            # removed on purpose: stays removed
        self.assertEqual([], sm.fix_entity_json(pr.root, 7, from_openjpa=True)[0])
        pr.close()

    def test_settings_of_the_project_win(self):
        pr = self.project(props="spring.jpa.open-in-view=true\n")
        changes, _ = sm.fix_entity_json(pr.root, 5, from_openjpa=True)
        self.assertEqual(1, len(changes), changes)                                          # only the JSON module
        self.assertNotIn("Hibernate.isInitialized", pr["src/main/java/a/web/ParentController.java"])
        pr.close()
        pr = self.project(extra={"src/main/java/a/WebConfig.java": "package a;\n\nclass WebConfig { OpenEntityManagerInViewFilter f; }\n"})
        sm.fix_entity_json(pr.root, 5, from_openjpa=True)
        self.assertNotIn("open-in-view", pr["src/main/resources/application.properties"])
        self.assertNotIn("Hibernate.isInitialized", pr["src/main/java/a/web/ParentController.java"])
        pr.close()

    def test_not_from_openjpa_only_aligns(self):
        pr = Project({"pom.xml": pom("<dependency><groupId>com.fasterxml.jackson.datatype</groupId>"
                                     "<artifactId>jackson-datatype-hibernate5-jakarta</artifactId><version>2.15.2</version></dependency>"),
                      "src/main/java/a/App.java": self.APP, "src/main/java/a/model/Parent.java": self.PARENT,
                      "src/main/java/a/JsonConfig.java": """
                          package a;

                          import com.fasterxml.jackson.datatype.hibernate5.jakarta.Hibernate5JakartaModule;
                          import org.springframework.context.annotation.Bean;

                          class JsonConfig {
                              @Bean Hibernate5JakartaModule m() { return new Hibernate5JakartaModule(); }
                          }
                          """})
        changes, todo = sm.fix_entity_json(pr.root, 6, from_openjpa=False)
        self.assertEqual((2, []), (len(changes), todo), changes)
        self.assertIn("<artifactId>jackson-datatype-hibernate6</artifactId></dependency>", pr["pom.xml"])
        java = pr["src/main/java/a/JsonConfig.java"]
        self.assertIn("import com.fasterxml.jackson.datatype.hibernate6.Hibernate6Module;\nimport org.springframework", java)
        self.assertIn("@Bean Hibernate6Module m() { return new Hibernate6Module(); }", java)
        self.assertFalse(pr.exists("src/main/java/a/HibernateJsonConfiguration.java"))
        self.assertNotIn("open-in-view", pr["pom.xml"])
        pr.close()

    def test_no_web(self):
        pr = Project({"pom.xml": pom().replace("spring-boot-starter-web", "spring-boot-starter-batch"),
                      "src/main/java/a/App.java": self.APP, "src/main/java/a/model/Parent.java": self.PARENT})
        self.assertEqual(([], []), sm.fix_entity_json(pr.root, 5, from_openjpa=True))
        pr.close()


class FetchPlanTest(unittest.TestCase):
    DAO = """\
package a;

import java.util.List;
import javax.persistence.*;
import org.apache.openjpa.persistence.OpenJPAEntityManager;
import org.apache.openjpa.persistence.OpenJPAPersistence;
import org.apache.openjpa.persistence.OpenJPAQuery;

public class Dao {
    @PersistenceContext
    private EntityManager em;

    Item load(long id) {
        OpenJPAEntityManager oem = OpenJPAPersistence.cast(em);
        oem.getFetchPlan().addFetchGroup("detail");
        return oem.find(Item.class, id);
    }

    Item unknown(long id) {
        OpenJPAEntityManager oem = OpenJPAPersistence.cast(em);
        oem.getFetchPlan().addFetchGroup("other");
        return oem.find(Item.class, id);
    }

    List<Item> list(int n) {
        OpenJPAQuery<Item> q = OpenJPAPersistence.cast(em.createQuery("select i from Item i", Item.class));
        q.getFetchPlan().setFetchBatchSize(n * 2);
        q.getFetchPlan().setReadLockMode(LockModeType.PESSIMISTIC_READ);
        return q.getResultList();
    }
}
"""
    ITEM = ("package a;\nimport javax.persistence.*;\nimport org.apache.openjpa.persistence.*;\n@Entity\n"
            "@FetchGroup(name = \"detail\", attributes = @FetchAttribute(name = \"text\"))\n"
            "public class Item {\n    @Id\n    private Long id;\n    @Lob\n    private String text;\n}\n")

    def test_query_settings_and_declared_groups(self):
        pr = Project({"pom.xml": pom(), "src/main/java/a/Dao.java": self.DAO, "src/main/java/a/Item.java": self.ITEM})
        sm.cm_openjpa_api(pr.root)
        got = pr["src/main/java/a/Dao.java"]
        self.assertIn('Collections.singletonMap("javax.persistence.loadgraph", oem.getEntityGraph("detail"))', got)
        self.assertIn("import java.util.Collections;", got)
        self.assertIn('q.setHint("org.hibernate.fetchSize", n * 2);', got)
        self.assertIn("q.setLockMode(LockModeType.PESSIMISTIC_READ);", got)
        self.assertNotIn('addFetchGroup("detail")', got)
        self.assertIn('addFetchGroup("other")', got)  # Item does not declare it: stays, and is reported
        pr.close()


class HibernateDifferencesTest(unittest.TestCase):
    """Differences found by running the same code on OpenJPA 3.2 and Hibernate 5.6/6.6/7.4."""
    FIXERS = ("fix_null_embeddeds", "fix_bulk_update_versions", "fix_null_query_parameters")
    ENTITY = """\
package a;

import javax.persistence.Embedded;
import javax.persistence.Entity;
import javax.persistence.Id;
import javax.persistence.Version;

@Entity
public class P {
    @Id
    private Long id;
    @Version
    private int ver;
    private String name;
    private Long amt;
    private Boolean flag;
    @Embedded
    private Adr adr;
%s}
"""
    ADR = """\
package a;

import javax.persistence.Embeddable;

@Embeddable
public class Adr {
    private String street;
%s}
"""

    def run_all(self, files):
        pr = Project({"pom.xml": pom(), "src/main/java/a/P.java": self.ENTITY % "", "src/main/java/a/Adr.java": self.ADR % "", **files})
        changes, todo = [], []
        for name in self.FIXERS:
            c, t = getattr(sm, name)(pr.root)
            changes += c
            todo += t
        before = {p: p.read_text() for p in pr.root.rglob("*.java")}
        for name in self.FIXERS:
            self.assertEqual([], getattr(sm, name)(pr.root)[0], name + " is not idempotent")
        self.assertEqual(before, {p: p.read_text() for p in pr.root.rglob("*.java")})
        return pr, changes, todo

    def test_embedded_object_is_created_after_loading(self):
        pr, _, todo = self.run_all({})
        got = pr["src/main/java/a/P.java"]
        self.assertIn("import javax.persistence.PostLoad;\n", got)
        self.assertIn("    @PostLoad\n    private void initEmbeddedOfP() {\n        if (adr == null) {\n            adr = new Adr();\n"
                      "        }\n    }\n}\n", got)
        self.assertEqual([], todo)
        pr.close()

    def test_embedded_object_uses_the_existing_callback(self):
        own = "\n    @javax.persistence.PostLoad\n    void loaded() {\n        name = \"x\";\n    }\n"
        pr, _, _ = self.run_all({"src/main/java/a/P.java": self.ENTITY % own})
        got = pr["src/main/java/a/P.java"]
        self.assertEqual(1, got.count("PostLoad"))
        self.assertIn("void loaded() {\n        if (adr == null) {\n            adr = new Adr();\n        }\n        name = ", got)
        pr.close()

    def test_embedded_objects_without_a_usable_empty_object(self):
        for member, why in (("    private int cnt;\n", "primitive"),
                            ("    public Adr(String s) {\n        street = s;\n    }\n", "no usable no-argument constructor")):
            pr, _, todo = self.run_all({"src/main/java/a/Adr.java": self.ADR % member})
            self.assertNotIn("PostLoad", pr["src/main/java/a/P.java"], member)
            self.assertEqual(1, len(todo), member)
            self.assertIn(why, todo[0])
            pr.close()
        for member, unset in (("    private String s = \"x\";\n", "value.s = null;"), ("    private Adr() {\n    }\n", "value = new Adr();"),
                              ("    public Adr() {\n        street = \"x\";\n    }\n", "value.street = null;")):
            pr, _, todo = self.run_all({"src/main/java/a/Adr.java": self.ADR % member})
            self.assertEqual([], todo)
            self.assertIn("adr = Adr.orEmpty(adr);", pr["src/main/java/a/P.java"], member)
            self.assertIn(unset, pr["src/main/java/a/Adr.java"])
            pr.close()

    def test_bulk_updates_increment_the_version(self):
        pr, _, _ = self.run_all({"src/main/java/a/Repo.java": """\
package a;

public interface Repo extends org.springframework.data.jpa.repository.JpaRepository<P, Long> {
    @Modifying
    @Query("update P p set p.name = ?1 " +
        "where p.id in (select x.id from P x where x.amt = 1)")
    int rename(String name);

    @Modifying
    @Query("update P set name = null")
    int clear();

    @Modifying
    @Query("update P p set p.name = 'a', p.ver = p.ver + 1 where p.id = 1")
    int own();
}
"""})
        got = pr["src/main/java/a/Repo.java"]
        self.assertIn('set p.name = ?1, p.ver = p.ver + 1 " +\n        "where p.id in (select x.id', got)
        self.assertIn('"update P set name = null, ver = ver + 1"', got)
        self.assertEqual(3, got.count("ver + 1"))
        pr.close()

    def test_null_parameters_compare_with_is_null(self):
        pr, _, todo = self.run_all({
            "src/main/java/a/Repo.java": """\
package a;

public interface Repo extends org.springframework.data.jpa.repository.JpaRepository<P, Long> {
    @Query("select p from P p where p.name = :n and p.amt <> :a")
    List<P> find(@Param("n") @Nullable String name, @Param("a") Long amt);

    @Query("select p from P p where p.amt = ?2 and p.name = ?1")
    List<P> called(String name, Long amt);

    @Query("select p from P p where (:n is null or p.name = :n)")
    List<P> optional(@Param("n") @Nullable String name);

    @Query("select p from P p where p.name = :n")
    List<P> never(@Param("n") String name);

    @Query("select p from P p where p.flag = :f")
    List<P> flag(@Param("f") @Nullable Boolean flag);
}
""",
            "src/main/java/a/Dao.java": """\
package a;

public class Dao {
    List<P> a(Repo repo) {
        return repo.called("x, y", null);
    }

    List<P> b(EntityManager em, Long amt) {
        TypedQuery<P> q = em.createQuery("select p from P p where p.amt = :amt", P.class);
        q.setParameter("amt", amt);
        return q.getResultList();
    }

    List<P> c(EntityManager em) {
        return this.b(em, null);
    }

    void d(EntityManager em) {
        em.createQuery("update P p set p.amt = :x, p.ver = 0 where p.id = 1").setParameter("x", null).executeUpdate();
    }
}
"""})
        repo, dao = pr["src/main/java/a/Repo.java"], pr["src/main/java/a/Dao.java"]
        self.assertIn('"select p from P p where (p.name = :n or p.name is null and cast(:n as string) is null) and p.amt <> :a"', repo)
        self.assertIn('"select p from P p where (p.amt = ?2 or p.amt is null and cast(?2 as long) is null) and p.name = ?1"', repo)
        self.assertIn('(:n is null or p.name = :n)"', repo)
        self.assertIn('where p.name = :n")', repo)
        self.assertIn('(p.flag = :f or p.flag is null and cast(:f as integer) is null)"', repo)
        self.assertEqual([], todo)
        self.assertIn('where (p.amt = :amt or p.amt is null and cast(:amt as long) is null)"', dao)
        self.assertIn("set p.amt = :x, p.ver = 0 where p.id = 1", dao)
        pr.close()


class LenientOpenJpaTest(unittest.TestCase):
    """Code and mappings OpenJPA accepted or read differently (each measured against OpenJPA 3.2)."""

    ROOM = """package a;
import javax.persistence.*;
@Entity
@Table(name = "ROOM", uniqueConstraints = @UniqueConstraint(columnNames = {"NAME", "NUM"}))
@NamedQueries({@NamedQuery(name = "Room.wrong", query = "select count(r) from Room r where r.id in (1, 2)")})
public class Room {
    @Id private Long id;
    private String name;
    private float size;
    private java.math.BigDecimal price;
    @ManyToOne private Owner owner;
    @OneToOne(mappedBy = "room") private Key key;
    public Owner getOwner() { return owner; }
    public void setOwner(Owner o) { owner = o; }
}
"""
    OWNER = """package a;
import javax.persistence.*;
@Entity
public class Owner {
    @Id private Long id;
    private String name;
    @Version private int ver;
}
"""
    KEY = """package a;
import javax.persistence.*;
@Entity
public class Key {
    @Id private Long id;
    @MapsId
    @OneToOne
    private Room room;
}
"""

    def project(self, body="", **extra):
        extra = {k.replace("__", "/") + ".java" if "." not in k else k: v for k, v in extra.items()}
        base = "src/main/java/a/"
        return Project({"pom.xml": pom(), base + "Room.java": self.ROOM, base + "Owner.java": self.OWNER, base + "Key.java": self.KEY,
                        base + "Dao.java": "package a;\nimport javax.persistence.*;\nimport java.util.*;\npublic class Dao {\n"
                                           "    private EntityManager em;\n" + body + "}\n",
                        **{(base + k if "/" not in k else k): v for k, v in extra.items()}})

    def dao(self, fixer, body, **extra):
        pr = self.project(body, **extra)
        self.addCleanup(pr.close)
        changes, todo = fixer(pr.root)
        once = pr["src/main/java/a/Dao.java"]
        self.assertEqual([], fixer(pr.root)[0])
        self.assertEqual(once, pr["src/main/java/a/Dao.java"])
        return once, changes, todo, pr

    def test_entities_with_nested_annotation_arguments_are_known(self):
        pr = self.project()
        self.addCleanup(pr.close)
        m = sm.EntityModel(pr.root)
        self.assertEqual({"Room": "Room", "Owner": "Owner", "Key": "Key"}, m.entity)
        self.assertEqual("id", m.id_of("Room"))
        self.assertIn("mappedBy", m.annotations("Room", "key"))

    def test_package_private_mapped_fields_are_known(self):
        pr = self.project(**{"Pkg.java": "package a;\n@Entity\nclass Pkg {\n    @Id\n    Long id;\n    @Column(name = \"a)b\")\n    Integer n;\n"
                                         "    void f() { Integer local = 1; }\n}\n"})
        self.addCleanup(pr.close)
        self.assertEqual({"id": ("Long", None), "n": ("Integer", None)}, sm.EntityModel(pr.root).fields["Pkg"])

    def test_version_behind_annotations_with_nested_arguments(self):
        for ann in ('@Version\n    ', '@Version @Column(name = "V", columnDefinition = "decimal(10)")\n    ',
                    '@Version\n    @X(a = @Y(b = @Z("c)")))\n    '):
            self.assertTrue(sm._WRAPPER_VERSION_RX.search(ann + "private Long ver;"), ann)
            self.assertFalse(sm._WRAPPER_VERSION_RX.search(ann + "private long ver;"), ann)

    def test_annotation_runs_without_a_field_are_read_once(self):
        t0 = time.time()
        self.assertEqual([], list(sm._model_fields("@Id " * 20000)))      # was quadratic: minutes
        self.assertLess(time.time() - t0, 5)

    def test_converters_openjpa_never_ran(self):
        pr = self.project(**{
            "Trim.java": "package a;\nimport javax.persistence.*;\n@Converter(autoApply = true)\npublic class Trim {}\n",
            "Conv.java": "package a;\nimport javax.persistence.Convert;\nimport javax.persistence.Entity;\n@Entity\npublic class Conv {\n    @Id private Long id;\n"
                         "    @Column(name = \"S\")\n    @Convert(converter = Trim.class)\n    private String s;\n}\n",
            "Keep.java": "package a;\nimport javax.persistence.Convert;\n@Entity\npublic class Keep {\n    @Id private Long id;\n"
                         "    @Convert(converter = Trim.class)\n    private Integer n;\n}\n"})
        self.addCleanup(pr.close)
        changes, _ = sm.fix_ignored_converters(pr.root)
        self.assertEqual(2, len(changes), changes)
        self.assertIn("@Converter\npublic class Trim", pr["src/main/java/a/Trim.java"])
        conv = pr["src/main/java/a/Conv.java"]
        self.assertNotIn("Convert", conv)
        self.assertIn('    @Column(name = "S")\n    private String s;', conv)
        self.assertIn("@Convert(converter = Trim.class)\n    private Integer n", pr["src/main/java/a/Keep.java"])
        self.assertEqual([], sm.fix_ignored_converters(pr.root)[0])

    def test_derived_ids(self):
        pr = self.project(**{
            "LineId.java": "package a;\n@Embeddable\npublic class LineId implements java.io.Serializable {\n    private Long roomNo;\n    @Column(name = \"NR\") private int no;\n}\n",
            "Line.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class Line {\n    @EmbeddedId private LineId id;\n    @MapsId(\"roomNo\")\n    @ManyToOne\n    private Room room;\n}\n",
            "Named.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class Named {\n    @Id private Long id;\n    @MapsId @OneToOne @JoinColumn(name = \"R\") private Room room;\n}\n",
            "Rel.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class Rel {\n    @Id @OneToOne private Room room;\n}\n"})
        self.addCleanup(pr.close)
        changes, todo = sm.fix_derived_ids(pr.root)
        self.assertEqual([], todo)
        self.assertEqual(3, len(changes), changes)
        self.assertIn('    @MapsId\n    @JoinColumn(name = "id")\n    @OneToOne', pr["src/main/java/a/Key.java"])
        self.assertIn('@MapsId("roomNo")\n    @JoinColumn(name = "roomNo")\n', pr["src/main/java/a/Line.java"])
        self.assertIn("class Rel implements java.io.Serializable {", pr["src/main/java/a/Rel.java"])
        self.assertEqual([], sm.fix_derived_ids(pr.root)[0])

    def test_optimistic_locks_without_version(self):
        dao, changes, _, pr = self.dao(sm.fix_optimistic_locks, """
    void a(Long id, Room r, Owner o) {
        em.find(Room.class, id, LockModeType.OPTIMISTIC);
        em.find(Owner.class, id, LockModeType.OPTIMISTIC);
        em.find(Room.class, id, LockModeType.PESSIMISTIC_WRITE);
        em.lock(r, LockModeType.READ);
        em.lock(o, LockModeType.READ);
        if (id == null)
            em.lock(r, LockModeType.WRITE);
        em.createQuery("select r from Room r").setLockMode(LockModeType.OPTIMISTIC).getResultList();
        em.createQuery("select o from Owner o", Owner.class).setLockMode(LockModeType.OPTIMISTIC).getResultList();
    }
""", **{"RoomRepository.java": "package a;\nimport org.springframework.data.jpa.repository.Lock;\nimport javax.persistence.LockModeType;\n"
                              "public interface RoomRepository extends JpaRepository<Room, Long> {\n    @Lock(LockModeType.OPTIMISTIC)\n    Room findByName(String n);\n}\n"})
        self.assertEqual(5, len(changes), changes)
        for x in ("em.find(Room.class, id);", "em.find(Owner.class, id, LockModeType.OPTIMISTIC)", "PESSIMISTIC_WRITE",
                  "em.lock(o, LockModeType.READ);\n        if (id == null)\n            { }", '"select r from Room r").getResultList()',
                  "Owner.class).setLockMode"):
            self.assertIn(x, dao)
        self.assertNotIn("em.lock(r", dao)
        repo = pr["src/main/java/a/RoomRepository.java"]
        self.assertNotIn("Lock", repo)
        self.assertIn("{\n    Room findByName", repo)

    def test_flush_mode_commit(self):
        body = """
    void a() {
        em.setFlushMode(FlushModeType.COMMIT);
        em.createQuery("select r from Room r").setFlushMode(FlushModeType.COMMIT).getResultList();
    }
"""
        dao, changes, _, _ = self.dao(lambda r: sm.fix_commit_flush_mode(r, {}), body)
        self.assertEqual(2, len(changes))
        self.assertNotIn("COMMIT", dao)
        dao, changes, _, _ = self.dao(lambda r: sm.fix_commit_flush_mode(r, {"openjpa.IgnoreChanges": "true"}), body)
        self.assertEqual([], changes)

    def test_remove_of_a_missing_row(self):
        dao, changes, _, _ = self.dao(sm.fix_null_removes, """
    void a(Long id) {
        em.remove(em.find(Room.class, id));
        Room r = em.find(Room.class, id);
        em.remove(r);
        Room s = em.find(Room.class, id);
        if (s == null) return;
        em.remove(s);
    }
""")
        self.assertEqual(2, len(changes), changes)
        self.assertIn("import java.util.*;", dao)
        self.assertIn("Optional.ofNullable(em.find(Room.class, id)).ifPresent(em::remove);", dao)
        self.assertIn("if (r != null) {\n            em.remove(r);\n        }", dao)
        self.assertIn("return;\n        em.remove(s);", dao)

    def test_query_result_classes(self):
        dao, changes, _, _ = self.dao(sm.fix_query_result_classes, """
    boolean a() { return em.createQuery("select r.id from Room r", Integer.class).getResultList().isEmpty(); }
    Object b() { return em.createQuery("select r.id, r.name from Room r", Room.class).getResultList(); }
    Object c() { return em.createQuery("select r from Room r", Room.class).getResultList(); }
    Object d() { return em.createQuery("select new a.Dto(r.id, r.name) from Room r", Dto.class).getResultList(); }
    Object e() { return em.createQuery("select r.id, r.name from Room r", Object[].class).getResultList(); }
    Object f() { TypedQuery<Integer> q = em.createNamedQuery("Room.wrong", Integer.class); return q; }
    Object g() { return em.createQuery("select r.unknown from Room r", Integer.class).getResultList(); }
""")
        self.assertEqual(3, len(changes), changes)
        self.assertIn('return ((TypedQuery<Integer>) em.createQuery("select r.id from Room r")).getResultList().isEmpty()', dao)
        self.assertIn('((TypedQuery<Room>) em.createQuery("select r.id, r.name from Room r")).getResultList()', dao)
        self.assertIn('q = (TypedQuery<Integer>) em.createNamedQuery("Room.wrong");', dao)

    def test_native_queries_for_entities_need_all_columns(self):
        dao, changes, todo, pr = self.dao(sm.fix_partial_native_entities, """
    Object a() { return em.createNativeQuery("select id, name from ROOM where id > 1", Room.class).getResultList(); }
    Object b() { return em.createNativeQuery("select r.id, r.name from ROOM r join OWNER o on o.id = r.owner_id", Room.class).getResultList(); }
    Object c() { return em.createNativeQuery("select * from ROOM", Room.class).getResultList(); }
    Object d() { return em.createNativeQuery("select id, name, ver from OWNER", Owner.class).getResultList(); }
    Object e() { return em.createNativeQuery("select distinct r.id, r.name from ROOM r", Room.class).getResultList(); }
""", **{"RoomRepository.java": "package a;\npublic interface RoomRepository extends JpaRepository<Room, Long> {\n"
                              "    @Query(value = \"select id, name from ROOM\", nativeQuery = true)\n    List<Room> all();\n}\n"})
        self.assertEqual(3, len(changes), changes)
        self.assertEqual(1, len(todo), todo)
        self.assertIn('"select * from ROOM where id > 1"', dao)
        self.assertIn('"select r.* from ROOM r join OWNER', dao)
        self.assertIn('"select * from ROOM"', pr["src/main/java/a/RoomRepository.java"])

    def test_native_queries_into_beans(self):
        body = """
    Object a() { return em.createNativeQuery("select id, name from ROOM", Row.class).setMaxResults(3).getResultList(); }
    Object b() { return em.createNativeQuery("select id from ROOM", Room.class).getResultList(); }
    Object c() { return em.createNativeQuery("select id, name from ROOM", Object[].class).getResultList(); }
    <T> Object d(Class<T> t) { return em.createNativeQuery("select id from ROOM", t).getResultList(); }
"""
        extra = {"Row.java": "package a;\npublic class Row {}\n",
                 "App.java": "package a;\n@SpringBootApplication\npublic class App {}\n"}
        dao, changes, _, pr = self.dao(sm.fix_native_beans, body, **extra)
        self.assertIn('NativeBeans.create(em, "select id, name from ROOM", Row.class).setMaxResults(3)', dao)
        self.assertIn('em.createNativeQuery("select id, name from ROOM").getResultList()', dao)
        self.assertIn('"select id from ROOM", Room.class)', dao)
        helper = next(p for p in pr.root.rglob("NativeBeans.java"))
        self.assertIn("setResultTransformer", helper.read_text())
        for p in pr.root.rglob("*.java"):
            p.write_text(p.read_text().replace("javax.persistence", "jakarta.persistence"))
        changes, todo = sm.fix_native_beans(pr.root)
        self.assertEqual(([1], []), ([len(changes)], todo), (changes, todo))
        self.assertIn("setTupleTransformer((values, columns) -> row(type, values, columns))", helper.read_text())
        self.assertNotIn("ResultTransformer;", helper.read_text())
        self.assertEqual(([], []), sm.fix_native_beans(pr.root))

    def test_fetch_in_count_queries(self):
        dao, changes, _, _ = self.dao(sm.fix_count_fetches, """
    Specification<Room> spec() {
        return (root, query, cb) -> {
            root.fetch("owner", JoinType.LEFT);
            return cb.equal(root.get("name"), "x");
        };
    }
    Specification<Room> guarded() {
        return (root, query, cb) -> {
            if (query.getResultType() != Long.class) {
                root.fetch("owner");
            }
            return null;
        };
    }
    Long count(CriteriaBuilder cb) {
        CriteriaQuery<Long> c = cb.createQuery(Long.class);
        Root<Room> r = c.from(Room.class);
        r.fetch("owner");
        c.select(cb.count(r));
        return em.createQuery(c).getSingleResult();
    }
""")
        self.assertEqual(2, len(changes), changes)
        self.assertIn('if (query.getResultType() != Long.class && query.getResultType() != long.class) {\n                root.fetch("owner", JoinType.LEFT);\n            }', dao)
        self.assertIn('r.join("owner");\n        c.select', dao)

    def test_inverse_one_to_one(self):
        dao, changes, _, _ = self.dao(sm.fix_inverse_one_to_one, """
    Object a() { return em.createQuery("select r from Room r where r.key is null and r.owner is null").getResultList(); }
    Object b() { return em.createQuery("select r from Room r where r.key is not null").getResultList(); }
    Object c() { return em.createQuery("select r.id, r.key from Room r where r.id > 1").getResultList(); }
    Object d() { return em.createQuery("select r.id, k from Room r left join r.key k").getResultList(); }
""")
        self.assertIn('where not exists (select key_.id from Key key_ where key_.room = r) and r.owner is null"', dao)
        self.assertIn('where exists (select key_.id', dao)
        self.assertIn('"select r.id, r_key from Room r join Key r_key on r_key.room = r where r.id > 1"', dao)
        self.assertIn('left join Key k on k.room = r"', dao)

    def test_ids_of_another_type(self):
        dao, changes, _, _ = self.dao(sm.fix_id_literal_types, """
    void a(Integer boxed, int i, String s, Long ok) {
        em.find(Room.class, 5);
        em.find(Room.class, boxed);
        em.find(Room.class, i);
        em.getReference(Room.class, s);
        em.find(Room.class, ok);
        em.find(Room.class, 7L);
    }
""")
        for x in ("Room.class, 5L)", "Room.class, boxed.longValue())", "Room.class, (long) i)", "Room.class, Long.valueOf(s))", "Room.class, ok)",
                  "Room.class, 7L)"):
            self.assertIn(x, dao)

    def test_averages_of_decimals_and_floats(self):
        dao, changes, _, _ = self.dao(sm.fix_jpql_avg_types, """
    Object a() { return em.createQuery("select avg(r.price), avg(r.size) from Room r").getSingleResult(); }
    Object b() { String q = "select avg(r.price) from Room r"; return em.createQuery(q, java.math.BigDecimal.class).getSingleResult(); }
    Object c() { return em.createQuery("select avg(r.price) from Room r", Double.class).getSingleResult(); }
""")
        self.assertIn('"select sum(r.price * 1.0000000000BD) / nullif(count(r.price), 0), cast(avg(r.size) as float) from Room r"', dao)
        self.assertIn('q = "select sum(r.price', dao)
        self.assertIn('"select avg(r.price) from Room r", Double.class', dao)

    def test_double_quoted_jpql_strings(self):
        dao, changes, _, _ = self.dao(sm.fix_jdbc_escape_literals, """
    Object a() { return em.createQuery("select r from Room r where r.name = \\"x\\" or r.name = 'a \\"b\\" c'").getResultList(); }
""")
        self.assertIn("r.name = 'x' or r.name = 'a \\\"b\\\" c'", dao)


class PythonVersionTest(unittest.TestCase):
    """The tool promises Python 3.9; before 3.12 an f-string expression may hold no backslash and not the string's own
    quotes - ast.parse(feature_version=...) does not notice, the file simply does not start there."""

    def test_f_strings_work_before_python_3_12(self):
        import tokenize
        if not hasattr(tokenize, "FSTRING_START"):
            self.skipTest("this Python rejects such strings itself")
        for name in ("spring_migrate.py", "spring_migrate_web.py"):
            stack, bad = [], []
            with open(Path(sm.__file__).parent / name, "rb") as f:
                for tok in tokenize.tokenize(f.readline):
                    quote = tok.string.lstrip("rRfFbBuU")
                    if tok.type == tokenize.FSTRING_START:
                        if quote in stack:
                            bad.append(tok.start[0])
                        stack.append(quote)
                    elif tok.type == tokenize.FSTRING_END:
                        stack.pop()
                    elif stack and tok.type != tokenize.FSTRING_MIDDLE and ("\\" in tok.string or tok.type == tokenize.STRING and stack[-1] in tok.string):
                        bad.append(tok.start[0])
            self.assertEqual([], bad, name)


class QueryMeaningTest(unittest.TestCase):
    """JPQL and Criteria queries that mean something else on Hibernate than on OpenJPA."""

    KID = """package a;
import javax.persistence.*;
@Entity
public class Kid {
    @Id private Long id;
    private String name;
    private Integer num;
    private boolean flag;
    @Enumerated(EnumType.STRING)
    private Art art;
    @ManyToOne(fetch = FetchType.LAZY)
    private Par par;
    @ManyToOne(optional = false)
    private Par must;
    public Long getId() { return id; }
    public Long getParentId() { return null; }
}
"""
    PAR = """package a;
import javax.persistence.*;
@Entity
public class Par {
    @Id private Long id;
    private String name;
    private Long other;
    @OneToMany(mappedBy = "par") private List<Kid> kids;
    public Long getOther() { return other; }
}
"""

    def project(self, body, **extra):
        return Project({"pom.xml": pom(), "src/main/java/a/Kid.java": self.KID, "src/main/java/a/Par.java": self.PAR,
                        "src/main/java/a/Art.java": "package a;\npublic enum Art { X, Y }\n",
                        "src/main/java/a/Dao.java": "package a;\nimport javax.persistence.*;\nimport java.util.*;\npublic class Dao {\n"
                                                    "    private EntityManager em;\n" + body + "}\n", **extra})

    def run_twice(self, fixer, pr):
        changes, todo = fixer(pr.root)
        once = pr["src/main/java/a/Dao.java"]
        again, _ = fixer(pr.root)
        self.assertEqual([], again)
        self.assertEqual(once, pr["src/main/java/a/Dao.java"])
        return once, changes, todo

    def test_null_references_stay_in_the_result(self):
        pr = self.project("""    void a(String x) {
        em.createQuery("select k.par from Kid k where k.name = :n order by k.id", Par.class);
        em.createQuery("select k.id, k.par from Kid k");
        em.createQuery("select new a.Dto(k.id, k.par) from Kid k");
        em.createQuery("select k from Kid k where k.par.name = 'a' or k.id = 1");
        em.createQuery("select k from Kid k where k.flag = true and (k.par.name like 'a%' or k.name is null)");
        String jpql = "select k from Kid k";
        jpql += " where k.par.name = :n or k.num = 2";
        em.createQuery(jpql, Kid.class);
        em.createQuery("select k.id from Kid k order by k.par");
        query("select k.par from Kid k where k.num > 1");
    }
    void keep() {
        em.createQuery("select k.must from Kid k");
        em.createQuery("select k from Kid k where k.par.name = 'a' and k.id = 1");
        em.createQuery("select k.par from Kid k where k.par.name = 'a'");
        em.createQuery("select k.par, count(k) from Kid k group by k.par");
        em.createQuery("select k from Kid k where k.par.name = 'a' and (k.par.name = 'b' or k.id = 1)");
        em.createNativeQuery("select k.par from Kid k");
    }
    List query(String q) {
        return em.createQuery(q).getResultList();
    }
""")
        keep = pr["src/main/java/a/Dao.java"].split("void keep()")[1]
        dao, changes, todo = self.run_twice(sm.fix_null_navigation, pr)
        self.assertEqual([], todo)
        self.assertEqual(keep, dao.split("void keep()")[1])
        for q in ("select k_par from Kid k left join k.par k_par where k.name = :n order by k.id",
                  "select k.id, k_par from Kid k left join k.par k_par",
                  "select new a.Dto(k.id, k_par) from Kid k left join k.par k_par",
                  "select k from Kid k left join k.par k_par where k_par.name = 'a' or k.id = 1",
                  "select k from Kid k left join k.par k_par where k.flag = true and (k_par.name like 'a%' or k.name is null)",
                  "select k from Kid k left join k.par k_par\"", " where k_par.name = :n or k.num = 2",
                  "select k.id from Kid k left join k.par k_par order by k_par.id",
                  "select k_par from Kid k left join k.par k_par where k.num > 1"):
            self.assertIn(q, dao)
        pr.close()

    def test_unused_range_variable(self):
        pr = self.project("""    void a() {
        em.createQuery("select count(k) from Kid k, Par p where k.id > 1");
        em.createQuery("select k from Kid k, Par p where k.par = p");
    }
""")
        dao, _, _ = self.run_twice(sm.fix_null_navigation, pr)
        self.assertIn('"select count(k) from Kid k where k.id > 1"', dao)
        self.assertIn('"select k from Kid k, Par p where k.par = p"', dao)
        pr.close()

    def test_every_row_stays_in_the_list(self):
        pr = self.project("""    List<Par> a() {
        return em.createQuery("select k.par from Kid k", Par.class).setMaxResults(3).getResultList();
    }
    List b() {
        Query q = em.createQuery("select p from Par p join p.kids k");
        q.setMaxResults(2);
        return q.getResultList();
    }
    List<Kid> c() {
        return em.createQuery("select k from Kid k join k.par p", Kid.class).getResultList();
    }
    List<Par> d() {
        return em.createQuery("select distinct p from Par p join p.kids k", Par.class).getResultList();
    }
    List<Par> e() {
        return em.createQuery("select p from Par p join fetch p.kids", Par.class).getResultList();
    }
""")
        dao, _, _ = self.run_twice(sm.fix_dropped_duplicates, pr)
        self.assertIn('return Stream.of(em.createQuery("select k.par from Kid k", Par.class).setMaxResults(3).getResultStream())'
                      ".flatMap(rows -> rows).collect(Collectors.toList());", dao)
        self.assertIn("return (List) Stream.<Stream<?>>of(q.getResultStream()).flatMap(rows -> rows).collect(Collectors.toList());", dao)
        self.assertEqual(3, dao.count(".getResultList()"))
        self.assertIn("import java.util.stream.Collectors;", dao)
        pr.close()

    def test_value_types(self):
        pr = self.project("""    void a() {
        em.createQuery("select k.id, k.num * 2, k.num + k.num, size(k.par.kids) from Kid k");
        em.createQuery("select case when k.flag = true then 1 else 0 end as f from Kid k", Long.class);
        em.createQuery("select mod(k.num, 2) from Kid k", Integer.class);
        em.createQuery("select k.num * 1.5, avg(k.num * 2) from Kid k");
        em.createQuery("select sum(k.num * 2), k.name from Kid k group by k.name");
    }
""")
        dao, _, _ = self.run_twice(sm.fix_jpql_value_types, pr)
        self.assertIn('"select k.id, cast(k.num * 2 as long), k.num + k.num, cast(size(k.par.kids) as long) from Kid k"', dao)
        self.assertIn('"select cast(case when k.flag = true then 1 else 0 end as long) as f from Kid k"', dao)
        self.assertIn('"select mod(k.num, 2) from Kid k", Integer.class', dao)
        self.assertIn('"select k.num * 1.5BD, cast(avg(k.num * 2) as long) from Kid k"', dao)
        self.assertIn('"select sum(k.num * 2), k.name from Kid k group by k.name"', dao)
        pr.close()

    def test_like_and_literals(self):
        pr = self.project("""    void a() {
        em.createQuery("select k from Kid k where k.num like '1%' and k.name like 'a%'");
        em.createQuery("select k from Kid k where k.name > {d '2020-01-31'} or k.name = {ts '2020-01-31 10:00:00'}");
    }
""")
        dao, _, _ = self.run_twice(sm.fix_like_on_numbers, pr)
        self.assertIn("where cast(k.num as string) like '1%' and k.name like 'a%'", dao)
        dao, _, _ = self.run_twice(sm.fix_jdbc_escape_literals, pr)
        self.assertIn("k.name > cast('2020-01-31' as date) or k.name = cast('2020-01-31 10:00:00' as timestamp)", dao)
        pr.close()

    def test_null_parameters_of_entities_and_enums(self):
        pr = self.project("""    void a(Par par, Art art) {
        em.createQuery("select k from Kid k where k.par = :p").setParameter("p", par);
        em.createQuery("select k from Kid k where k.art = :a").setParameter("a", art);
    }
    void b(Par par) {
        if (par == null) {
            return;
        }
        em.createQuery("select k from Kid k where k.id = 1 and k.par = :p").setParameter("p", par);
    }
    void c() {
        a(null, null);
        b(null);
    }
""")
        dao, _, todo = self.run_twice(sm.fix_null_query_parameters, pr)
        self.assertEqual([], todo)
        self.assertIn('where (k.par = :p or k.par is null and :pIsNull = 1)").setParameter("p", par).setParameter("pIsNull", par == null ? 1 : 0);', dao)
        self.assertIn("where (k.art = :a or k.art is null and cast(:a as string) is null)", dao)
        self.assertIn('where k.id = 1 and k.par = :p"', dao)
        pr.close()

    def test_find_without_an_id(self):
        pr = self.project("""    Kid a(Long id, Par p, Kid k) {
        Kid x = em.find(Kid.class, id);
        Par y = em.find(Par.class, p.getOther());
        Kid z = em.find(Kid.class, k.getId());
        return em.find(Kid.class, id);
    }
    Kid b(Long id) {
        return id == null ? null : em.find(Kid.class, id);
    }
    void c() {
        a(null, null, null);
        b(null);
    }
""")
        dao, _, _ = self.run_twice(sm.fix_null_lookups, pr)
        self.assertIn("Kid x = id == null ? null : em.find(Kid.class, id);", dao)
        self.assertIn("Par y = p.getOther() == null ? null : em.find(Par.class, p.getOther());", dao)
        self.assertIn("Kid z = em.find(Kid.class, k.getId());", dao)
        self.assertEqual(3, dao.count("id == null ? null : em.find(Kid.class, id)"))
        pr.close()

    def test_criteria(self):
        pr = self.project("""    List<Kid> a(CriteriaBuilder cb, Par par) {
        CriteriaQuery<Kid> q = cb.createQuery(Kid.class);
        Root<Kid> r = q.from(Kid.class);
        q.where(cb.or(cb.equal(r.get("par").get("name"), "a"), cb.equal(r.get("name"), "b")), cb.equal(r.get("par"), par), cb.like(r.<String>get("num"), "1%"));
        return em.createQuery(q).getResultList();
    }
    List<Object> b(CriteriaBuilder cb) {
        CriteriaQuery<Object> q = cb.createQuery();
        Root<Kid> r = q.from(Kid.class);
        q.select(r.get("par"));
        return em.createQuery(q).getResultList();
    }
    List<String> d(CriteriaBuilder cb) {
        CriteriaQuery<String> q = cb.createQuery(String.class);
        Root<Kid> r = q.from(Kid.class);
        q.select(r.get("name")).distinct(true).orderBy(cb.asc(r.get("num")));
        return em.createQuery(q).getResultList();
    }
    void c() {
        a(null, null);
    }
""")
        dao, _, _ = self.run_twice(sm.fix_criteria_nulls, pr)
        self.assertIn('cb.equal(r.join("par", JoinType.LEFT).get("name"), "a")', dao)
        self.assertIn('par == null ? cb.isNull(r.get("par")) : cb.equal(r.get("par"), par)', dao)
        self.assertIn('cb.like(r.get("num").as(String.class), "1%")', dao)
        self.assertIn('q.select(r.join("par", JoinType.LEFT));\n        return Stream.of(em.createQuery(q).getResultStream()).flatMap(rows -> rows).collect(Collectors.toList());', dao)
        self.assertIn('q.select(r.get("name")).groupBy(r.get("name"), r.get("num")).orderBy(cb.asc(r.get("num")));', dao)
        self.assertIn("import javax.persistence.criteria.JoinType;", dao)
        pr.close()

    def test_duplicate_key_catches(self):
        body = """    void a(Kid k) {
        try {
            em.flush();
        } catch (EntityExistsException e) {
            log(e);
        }
        try {
            em.flush();
        } catch (EntityExistsException e) {
            log(e);
        } catch (RuntimeException e) {
            log(e);
        }
    }
"""
        pr = self.project(body)
        dao, _, _ = self.run_twice(sm.fix_entity_exists_catches, pr)
        self.assertIn("} catch (PersistenceException e) {\n            if (!(e instanceof EntityExistsException || e instanceof ConstraintViolationException "
                      "|| e.getCause() instanceof ConstraintViolationException)) {\n                throw e;", dao)
        self.assertEqual(1, dao.count("catch (EntityExistsException e)"))
        for f in ("Dao", "Kid", "Par"):
            path = pr.root / f"src/main/java/a/{f}.java"
            path.write_text(path.read_text().replace("javax.persistence", "jakarta.persistence"))
        dao, _, _ = self.run_twice(sm.fix_entity_exists_catches, pr)
        self.assertEqual(1, dao.count("catch (EntityExistsException | ConstraintViolationException e)"))
        pr.close()

    def test_char_columns(self):
        kid = self.KID.replace("    private boolean flag;", "    private char kind;\n    @Column(name = \"C\") private Character other;")
        for url, n in (("jdbc:oracle:thin:@x", 2), ("jdbc:db2://x", 0)):
            pr = Project({"pom.xml": pom(), "src/main/java/a/Kid.java": kid,
                          "src/main/java/a/Dao.java": "package a;\nclass Dao {\n    void a() {\n        em.createQuery(\"select k from Kid k where "
                                                      "k.kind = 'A' or k.other in ('B', 'C') or k.name = 'D'\");\n    }\n}\n",
                          "src/main/resources/application.properties": f"spring.datasource.url={url}\n"})
            sm.fix_char_columns(pr.root)
            t = pr["src/main/java/a/Kid.java"]
            self.assertIn("k.kind = 65 or k.other in (66, 67) or k.name = 'D'" if n else "k.kind = 'A' or k.other in ('B', 'C')",
                          pr["src/main/java/a/Dao.java"])
            self.assertEqual(n, t.count("@Convert(converter = CharAsNumber.class)"))
            self.assertEqual(n > 0, any(p.name == "CharAsNumber.java" for p in pr.root.rglob("*.java")))
            self.assertEqual([], sm.fix_char_columns(pr.root)[0])
            pr.close()

    def test_timestamp_versions_in_bulk_updates(self):
        pr = self.project("""    void a() {
        em.createQuery("update T t set t.s = 'x' where t.id = 1").executeUpdate();
    }
""", **{"src/main/java/a/T.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class T {\n    @Id private Long id;\n    private String s;\n"
                                  "    @Version private java.sql.Timestamp ver;\n}\n"})
        dao, _, todo = self.run_twice(sm.fix_bulk_update_versions, pr)
        self.assertEqual([], todo)
        self.assertIn("set t.s = 'x', t.ver = current_timestamp where t.id = 1", dao)
        pr.close()

    def test_embeddables_with_values_of_their_own(self):
        pr = Project({"pom.xml": pom(), "src/main/java/a/E.java": """package a;
import javax.persistence.*;
@Entity
public class E {
    @Id private Long id;
    @Embedded private Adr adr;
}
""", "src/main/java/a/Adr.java": """package a;
import javax.persistence.*;
@Embeddable
public class Adr {
    private String land = "AT";
    private Integer count = 0;
    @Embedded private Ort ort;

    protected Adr() {
    }
}
""", "src/main/java/a/Ort.java": """package a;
import javax.persistence.*;
@Embeddable
public class Ort {
    private String plz;
}
"""})
        _, todo = sm.fix_null_embeddeds(pr.root)
        self.assertEqual([], todo)
        self.assertIn("    private void initEmbeddedOfE() {\n        adr = Adr.orEmpty(adr);\n    }", pr["src/main/java/a/E.java"])
        self.assertIn("""    public static Adr orEmpty(Adr value) {
        if (value == null) {
            value = new Adr();
            value.land = null;
            value.count = null;
        }
        value.ort = Ort.orEmpty(value.ort);
        return value;
    }
""", pr["src/main/java/a/Adr.java"])
        self.assertIn("value = new Ort();\n        }\n        return value;", pr["src/main/java/a/Ort.java"])
        self.assertEqual(([], []), sm.fix_null_embeddeds(pr.root))
        pr.close()

    def test_fetch_plans(self):
        pr = self.project("""    void a() {
        OpenJPAEntityManager oem = OpenJPAPersistence.cast(em);
        oem.getFetchPlan().addFetchGroup("full");
        Par p = oem.find(Par.class, 1L);
        List<Par> l = oem.createQuery("select p from Par p", Par.class).getResultList();
        oem.getFetchPlan().removeFetchGroup("full");
    }
    void b() {
        TypedQuery<Par> q = em.createQuery("select p from Par p", Par.class);
        FetchPlan plan = OpenJPAPersistence.cast(q).getFetchPlan();
        plan.addFetchGroup("full");
        plan.addField(Par.class, "name");
        q.getResultList();
    }
""")
        par = pr.root / "src/main/java/a/Par.java"
        par.write_text(par.read_text().replace("@Entity\n", '@Entity\n@FetchGroup(name = "full", attributes = { @FetchAttribute(name = "kids") })\n')
                       .replace("import javax.persistence.*;", "import javax.persistence.*;\nimport org.apache.openjpa.persistence.FetchGroup;\n"
                                                               "import org.apache.openjpa.persistence.FetchAttribute;"))
        dao = pr.root / "src/main/java/a/Dao.java"
        dao.write_text(dao.read_text().replace("import java.util.*;", "import java.util.*;\nimport org.apache.openjpa.persistence.*;"))
        _, todo = sm.cm_openjpa_api(pr.root)
        d = pr["src/main/java/a/Dao.java"]
        self.assertNotIn("FetchPlan", d)
        self.assertEqual([], todo)
        self.assertIn('oem.find(Par.class, 1L, Collections.singletonMap("javax.persistence.loadgraph", oem.getEntityGraph("full")));', d)
        self.assertIn('Par.class).setHint("javax.persistence.loadgraph", oem.getEntityGraph("full")).getResultList();', d)
        self.assertIn("""        EntityGraph<Par> parGraph = em.createEntityGraph(Par.class);
        parGraph.addAttributeNodes("kids", "name");
        q.setHint("javax.persistence.loadgraph", parGraph);
        q.getResultList();
""", d)
        pr.close()


class HangGuardTest(unittest.TestCase):
    """A migration must end: no endless parsing loops, no build that waits forever, no network lookup that blocks."""

    def quiet(self, fn, *a, **k):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            r = fn(*a, **k)
        return r, out.getvalue()

    def test_field_after_unbalanced_annotation_ends(self):
        import threading
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", sm.field_after('class A {\n  @Column(name = "x"\n  private int a;\n// end', 10)),
                             daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "field_after loops on an unterminated annotation")
        self.assertIsNone(box["r"])
        self.assertEqual(sm.field_after('class A {\n  @Column(name = "x")\n  private int a;\n}', 10)[:2], ("int", "a"))

    def test_walk_sees_changes_and_skips_tool_dirs(self):
        pr = Project({"src/main/java/a/A.java": "class A {}", ".history/src/A_2024.java": "class A {}",
                      "front/node_modules/x/y.js": "", ".m2/repository/p.pom": "", "target/gen/G.java": ""})
        names = lambda: sorted(p.relative_to(pr.root).as_posix() for p in sm.walk(pr.root))
        self.assertEqual(["src/main/java/a/A.java"], names())
        (pr.root / "src/main/java/a/B.java").write_text("class B {}")
        (pr.root / "src/main/java/b").mkdir()
        (pr.root / "src/main/java/b/C.java").write_text("class C {}")
        self.assertEqual(["src/main/java/a/A.java", "src/main/java/a/B.java", "src/main/java/b/C.java"], names())
        (pr.root / "src/main/java/a/A.java").unlink()
        self.assertEqual(["src/main/java/a/B.java", "src/main/java/b/C.java"], names())
        pr.close()

    def test_module_of_follows_new_build_files(self):
        pr = Project({"pom.xml": "<project/>", "web/src/main/java/a/A.java": "class A {}"})
        java = pr.root / "web/src/main/java/a/A.java"
        self.assertEqual(pr.root, sm.module_of(java, pr.root))
        sm.write_file(pr.root / "web/pom.xml", "<project/>")
        self.assertEqual(pr.root / "web", sm.module_of(java, pr.root))
        pr.close()

    def test_silent_build_is_stopped_with_its_children(self):
        import os
        old = sm.IDLE_TIMEOUT, sm.IDLE_CPU_WINDOW
        sm.IDLE_TIMEOUT, sm.IDLE_CPU_WINDOW = 3, 1
        log = Path(tempfile.mkdtemp()) / "x.log"
        try:
            # a parent that prints once and waits on a child that hangs: both must be gone afterwards
            code, out = self.quiet(sm.run, [sys.executable, "-c",
                                            "import subprocess, sys, time; print('started', flush=True); "
                                            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']); "
                                            "print('child', c.pid, flush=True); c.wait()"], Path("."), log, dict(os.environ))
        finally:
            sm.IDLE_TIMEOUT, sm.IDLE_CPU_WINDOW = old
        self.assertEqual(sm.TIMEOUT_EXIT, code)
        text = log.read_text()
        self.assertIn("STOPPED: no output", text)
        self.assertIn("no CPU use", text)
        self.assertIn("STOPPED", out)
        child = int(re.search(r"child (\d+)", text).group(1))
        if os.name != "nt":
            import time
            for _ in range(50):
                try:
                    os.kill(child, 0)
                except OSError:
                    break
                try:                                    # reaped by init only when it is a zombie of ours: check its state
                    if Path(f"/proc/{child}/stat").read_text().split(")")[-1].split()[0] == "Z":
                        break
                except OSError:
                    break
                time.sleep(0.1)
            else:
                self.fail("the hanging child process of the build is still running")

    def test_silent_but_computing_build_gets_more_time(self):
        """OpenRewrite prints nothing while it applies the recipes: CPU use is not a hang - up to IDLE_BUSY_FACTOR x idle."""
        import os
        old = sm.IDLE_TIMEOUT, sm.IDLE_CPU_WINDOW, sm.IDLE_BUSY_FACTOR
        log = Path(tempfile.mkdtemp()) / "x.log"
        try:
            sm.IDLE_TIMEOUT, sm.IDLE_CPU_WINDOW, sm.IDLE_BUSY_FACTOR = 1, 1, 10
            code, out = self.quiet(sm.run, [sys.executable, "-c", "import time\nt = time.time()\n"
                                            "while time.time() - t < 5: pass\nprint('done', flush=True)"],
                                   Path("."), log, dict(os.environ))
            self.assertEqual(0, code, log.read_text())
            self.assertIn("keeps computing", out)
            sm.IDLE_BUSY_FACTOR = 3                     # silent and busy beyond 3 x idle: an endless loop
            code, out = self.quiet(sm.run, [sys.executable, "-c", "while True: pass"], Path("."), log, dict(os.environ))
            self.assertEqual(sm.TIMEOUT_EXIT, code)
            self.assertIn("although it kept computing", log.read_text())
        finally:
            sm.IDLE_TIMEOUT, sm.IDLE_CPU_WINDOW, sm.IDLE_BUSY_FACTOR = old
        self.assertGreater(sm._ps_seconds("1-02:03:04.5"), 93784)
        self.assertEqual(65.25, sm._ps_seconds("1:05.25"))

    def test_jvm_out_of_memory_is_stopped_and_gets_more_heap(self):
        """A JVM short of heap spends nearly all its time collecting garbage: busy and silent, so it ran up to 90 minutes
        before it was stopped. Its GC time (jstat) now stops it within minutes, and OpenRewrite runs again with more heap."""
        import os
        import types
        from unittest import mock
        table = ("  S0     S1     E      O      M     CCS    YGC     YGCT     FGC    FGCT     CGC    CGCT       GCT   \n"
                 "     -      -   0,00  99,17  40,68   6,43  18271    7,053   162    1,916  1348    0,240    9,208\n")
        with mock.patch.object(sm.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=table)):
            self.assertEqual((9.208, 99.17), sm._gc_state("jstat", 1))               # a German locale's commas
        with mock.patch.object(sm.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="1 not found\n")):
            self.assertIsNone(sm._gc_state("jstat", 1))

        def starving(readings):
            it = iter(readings)
            with mock.patch.object(sm, "_tree_processes", lambda p: [(7, "sh", 0.0), (8, "java", 1.0)]), \
                    mock.patch.object(sm, "_gc_state", lambda tool, pid: next(it)), \
                    mock.patch.object(sm, "_jstat", lambda env: "jstat"):
                seen = {}
                self.assertIsNone(sm._starving_jvm(None, {}, seen, 100.0))         # the first reading
                return sm._starving_jvm(None, {}, seen, 160.0)
        self.assertIn("out of memory - its JVM spent 92% of the last 60 s", starving([(10.0, 99.0), (65.0, 99.5)]))
        self.assertIsNone(starving([(10.0, 92.0), (14.0, 93.0)]))                  # a full heap, but little GC
        self.assertIsNone(starving([(10.0, 50.0), (65.0, 55.0)]))                  # much GC, but room on the heap

        old = sm.GC_CHECK_AFTER, sm.GC_WINDOW
        log = Path(tempfile.mkdtemp()) / "x.log"
        try:
            sm.GC_CHECK_AFTER, sm.GC_WINDOW = 1, 1
            import time
            with mock.patch.object(sm, "_tree_processes", lambda p: [(p.pid, "java", 0.0)]), \
                    mock.patch.object(sm, "_gc_state", lambda tool, pid: (time.time(), 99.0)), \
                    mock.patch.object(sm, "_jstat", lambda env: "jstat"):
                code, out = self.quiet(sm.run, [sys.executable, "-c", "print('[INFO] Running recipe', flush=True)\n"
                                                "import time\ntime.sleep(60)"], Path("."), log, dict(os.environ))
        finally:
            sm.GC_CHECK_AFTER, sm.GC_WINDOW = old
        self.assertEqual(sm.TIMEOUT_EXIT, code)
        self.assertIn("STOPPED: out of memory - its JVM spent 100% of the last", log.read_text())
        self.assertTrue(sm.ran_out_of_memory(log))
        with log.open("a") as fh:
            fh.write("\n$ mvn again\n[INFO] BUILD SUCCESS\n")
        self.assertFalse(sm.ran_out_of_memory(log))                                  # only the last command counts

        root = Path(tempfile.mkdtemp())
        env = {}
        self.assertEqual("4.0 GB -> 9 GB", sm.raise_maven_heap(root, env, 16 << 30))    # default: a quarter of 16 GB
        self.assertEqual("-Xmx9g", env["MAVEN_OPTS"])
        self.assertIsNone(sm.raise_maven_heap(root, env, 16 << 30))                  # it has 9 GB: nothing more to give
        (root / ".mvn").mkdir()
        (root / ".mvn" / "jvm.config").write_text("-Xmx2048m -Dfile.encoding=UTF-8\n")
        env = {"MAVEN_OPTS": "-Dx=1"}
        self.assertEqual("2.0 GB -> 4 GB", sm.raise_maven_heap(root, env, 8 << 30))
        self.assertEqual("-Dx=1 -Xmx4g", env["MAVEN_OPTS"])                           # after jvm.config: it wins
        self.assertIsNone(sm.raise_maven_heap(root, {"MAVEN_OPTS": "-Xmx12g"}, 16 << 30))
        self.assertIsNone(sm.raise_maven_heap(root, {}, 0))                          # memory unknown

    def test_running_step_and_live_build_output(self):
        """Each labelled build announces itself with its log (the dashboard follows it); --live shows its output too."""
        import os
        log = Path(tempfile.mkdtemp()) / "b.log"
        code, out = self.quiet(sm.run, [sys.executable, "-c", "print('[INFO] Building a 1')\nprint('Tests run: 2')"],
                               Path("."), log, dict(os.environ), label="build + tests (2-boot-3.5)")
        self.assertEqual(0, code)
        self.assertEqual(f"  > build + tests (2-boot-3.5) - log: {log}\n", out)
        old = sm.LIVE_OUTPUT
        try:
            sm.LIVE_OUTPUT = True
            code, out = self.quiet(sm.run, [sys.executable, "-c", "import time\nprint('one', flush=True)\ntime.sleep(2.5)\n"
                                            "print('two', end='')"], Path("."), log, dict(os.environ), label="tests")
        finally:
            sm.LIVE_OUTPUT = old
        self.assertEqual(f"  > tests - log: {log}\n    | one\n    | two\n", out)   # not the earlier run's lines
        self.assertEqual("[####################]", sm.progress_bar(5, 5))
        self.assertEqual("[##########..........]", sm.progress_bar(2, 4))
        self.assertEqual("[....................]", sm.progress_bar(0, 3))
        self.assertTrue(sm.build_parser().parse_args(["migrate", ".", "--live"]).live)

    def test_finished_build_returns_its_exit_code(self):
        import os
        log = Path(tempfile.mkdtemp()) / "x.log"
        code, out = self.quiet(sm.run, [sys.executable, "-c", "print('[INFO] Building a 1'); raise SystemExit(3)"],
                               Path("."), log, dict(os.environ))
        self.assertEqual(3, code)
        self.assertIn("[INFO] Building a 1", log.read_text())
        self.assertEqual("[INFO] Building a 1", sm._log_activity(log))
        self.assertEqual("", out)

    def test_progress_lines_while_a_build_runs(self):
        import os
        old = sm.HEARTBEAT
        sm.HEARTBEAT = 1
        log = Path(tempfile.mkdtemp()) / "x.log"
        try:
            code, out = self.quiet(sm.run, [sys.executable, "-c", "import time; print('[INFO] Running com.acme.SlowTest', flush=True); "
                                                                  "time.sleep(5)"], Path("."), log, dict(os.environ), label="tests")
        finally:
            sm.HEARTBEAT = old
        self.assertEqual(0, code)
        self.assertIn("... tests: ", out)
        self.assertIn("[INFO] Running com.acme.SlowTest", out)

    def test_unreachable_host_is_asked_once(self):
        import socket
        import time
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)                       # accepts connections, never answers
        url = f"http://127.0.0.1:{srv.getsockname()[1]}/maven-metadata.xml"
        old = sm.OFFLINE
        sm.OFFLINE = False
        try:
            t0 = time.time()
            r, out = self.quiet(sm.http_get, url, timeout=1)
            self.assertIsNone(r)
            self.assertIn("not reachable", out)
            t1 = time.time()
            r, out = self.quiet(sm.http_get, url + "?2", timeout=1)
            self.assertIsNone(r)
            self.assertLess(time.time() - t1, 0.5)          # not asked again
            self.assertLess(t1 - t0, 12)
        finally:
            sm.OFFLINE = old
            sm._HOSTS_DOWN.clear()
            srv.close()

    def test_checkpoint_commits_skip_hooks_and_signing(self):
        import os
        import shutil
        import subprocess
        if not shutil.which("git"):
            self.skipTest("git not installed")
        pr = Project({"a.txt": "a"})
        g = lambda *a: subprocess.run(["git", *a], cwd=pr.root, capture_output=True, text=True)
        g("init", "-q")
        g("config", "user.email", "t@example.invalid")
        g("config", "user.name", "t")
        g("config", "commit.gpgsign", "true")
        g("config", "gpg.program", "false")            # signing would fail (or prompt for a passphrase)
        hook = pr.root / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        sm.git(pr.root, "add", "-A")
        sm.git(pr.root, "commit", "-q", "-m", "chore(migration): x")
        self.assertIn("chore(migration): x", g("log", "--format=%s").stdout)
        pr.close()

    def test_a_signal_while_a_build_starts_stops_it_too(self):
        """It used to be raised between starting the process and guarding it: the build kept running on its own."""
        import os
        import signal
        from unittest import mock
        if os.name == "nt":
            self.skipTest("POSIX signals")
        tmp = Path(tempfile.mkdtemp())
        started, original = [], sm._popen

        def popen(*a):
            started.append(original(*a))
            os.kill(os.getpid(), signal.SIGTERM)
            return started[0]
        previous = sm._interrupt_on_signals()
        try:
            with mock.patch.object(sm, "_popen", popen), self.assertRaises(KeyboardInterrupt):
                sm.run([sys.executable, "-c", "import time; time.sleep(60)"], tmp, tmp / "b.log", dict(os.environ))
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        self.assertIsNotNone(started[0].poll())
        self.assertFalse(sm._HELD["on"])

    def test_sigterm_stops_the_running_build_too(self):
        import os
        import signal
        import subprocess
        import time
        if os.name == "nt":
            self.skipTest("POSIX signals")
        tmp = Path(tempfile.mkdtemp())
        log = tmp / "b.log"
        script = (f"import os, sys; sys.path.insert(0, {str(Path(sm.__file__).parent)!r}); import spring_migrate as sm; "
                  f"from pathlib import Path; sm._interrupt_on_signals()\n"
                  f"try:\n    sm.run([sys.executable, '-c', 'import os, time; print(\"pid\", os.getpid(), flush=True); time.sleep(600)'], "
                  f"Path('.'), Path({str(log)!r}), dict(os.environ))\n"
                  f"except KeyboardInterrupt:\n    print('stopped', flush=True)\n")
        cli = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        for _ in range(100):
            m = re.search(r"pid (\d+)", log.read_text() if log.exists() else "")
            if m:
                break
            time.sleep(0.1)
        self.assertTrue(m, "the build did not start")
        cli.send_signal(signal.SIGTERM)
        out, _ = cli.communicate(timeout=60)
        self.assertIn("stopped", out)
        build = int(m.group(1))
        for _ in range(50):
            try:
                os.kill(build, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail("the build kept running after the CLI was terminated")

    def test_stalled_python_step_leaves_its_stack(self):
        import time
        f = (Path(tempfile.mkdtemp()) / "stacks.log").open("w+", encoding="utf-8")
        old = sm.PY_STALL, sm._STALL["file"]
        sm.PY_STALL, sm._STALL["file"] = 1, f
        try:
            sm._stall_watch(True)
            t0 = time.time()
            while time.time() - t0 < 2.5:          # a step that does not come back
                pass
        finally:
            sm._stall_watch(False)
            sm.PY_STALL, sm._STALL["file"] = old
        f.seek(0)
        dump = f.read()
        f.close()
        self.assertIn("test_stalled_python_step_leaves_its_stack", dump)
        self.assertIn("most recent call first", dump)

    def test_progress_names_the_running_function(self):
        import sys as _sys
        pr = Project({"a.txt": "a"})
        g = sm.walk(pr.root)
        next(g)
        self.assertRegex(sm._stack_where(g.gi_frame), r"^walk:\d+$")     # the tool's frames, innermost with its line
        self.assertEqual("?", sm._stack_where(_sys._getframe()))         # a test frame is not the tool's
        g.close()
        pr.close()

    def test_no_function_defined_twice(self):
        """In a 15k-line file a second definition silently replaces the first for every caller."""
        import ast
        import collections
        tree = ast.parse(Path(sm.__file__).read_text(encoding="utf-8"))
        seen = collections.Counter(n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)))
        self.assertEqual({}, {k: v for k, v in seen.items() if v > 1})

    def test_connection_errors_of_tests_are_counted(self):
        log = Path(tempfile.mkdtemp()) / "b.log"
        log.write_text("[INFO] Running a.FooIT\n" + "Caused by: java.net.ConnectException: Connection refused\n" * 3)
        off, hits, first = sm._count_env_problems(log, 0, 0, "")
        self.assertEqual((3, "Caused by: java.net.ConnectException: Connection refused"), (hits, first))
        with log.open("a") as fh:
            fh.write("com.ibm.db2.jcc.am.DisconnectNonTransientConnectionException: ERRORCODE=-4499\n")
        self.assertEqual(4, sm._count_env_problems(log, off, hits, first)[1])     # only the new part is read

    def test_statement_scanner_on_truncated_code(self):
        """Fuzzing found KeyError/IndexError in _match_close for code cut off after try/do/catch/switch."""
        src = textwrap.dedent("""\
            void m() {
                try (var r = open()) { a(); } catch (IOException e) { b(); } finally { c(); }
                do { x++; } while (x < 3);
                switch (k) { case 1: y(); break; default: z(); }
                if (a) b(); else { c(); }
                synchronized (this) { d(); }
            }""")
        for cut in range(len(src) + 1):
            for text in (src[:cut], src[:cut] + "E", src[:cut] + "}" + src[cut:]):
                mask = sm.java_code_mask(text)
                for i in range(len(mask) + 2):
                    self.assertGreaterEqual(sm._match_close(mask, i), i if i < len(mask) else 0)
                sm._block_statements(mask, 0, len(mask))
                sm._compound_parts(mask, 0, len(mask))
                b = mask.find("{")
                if b >= 0:
                    sm._block_statements(mask, b + 1, sm._match_close(mask, b))
        self.assertEqual(4, sm._match_close("(a())", 0))
        self.assertEqual(3, sm._match_close("x (y", 2))                   # never closed: the last index
        self.assertEqual(0, sm._match_close("x", 0))                      # no bracket: i itself

    def test_method_headers_are_found_in_linear_time(self):
        """A 30 KB one-line string literal (all blanks in the mask) took the old method expression hours."""
        import time
        lit = "x" * 30000
        src = ("@Service\n@Transactional\npublic class S {\n"
               f'    private static final String SQL = "{lit}";\n'
               "    static final int[] IDS = {" + "1, " * 5000 + "};\n"
               "    @Autowired private FooRepository repo;\n"
               "    public @Nullable String plain() { return null; }\n"
               "    public static <T extends Comparable<T>> List<T> sorted(List<T> in) throws java.io.IOException, X { return in; }\n"
               "    @Operation(responses = @ApiResponse(content = @Content(schema = @Schema(implementation = Foo.class))))\n"
               "    public Foo update(Long id) {\n"
               "        Foo foo = repo.findById(id).orElseThrow();\n"
               f'        foo.setName("{lit}"); // {lit}\n'
               "        return repo.save(foo);\n"
               "    }\n"
               "    S(Long id) { }\n"
               "    Runnable r = new Runnable() { public void run() { } };\n"
               "}\n")
        t = time.perf_counter()
        heads = [m.group("name") for m in sm._method_heads(sm.java_code_mask(src))]
        found = sm.analyze_redundant_merges(src, {"Foo"}, {}, {})
        nested = sm.analyze_redundant_merges("class A {\n" + "void f() {" * 3000, {"Foo"}, {}, {})   # never closed
        self.assertLess(time.perf_counter() - t, 3)
        self.assertEqual(["plain", "sorted", "update", "S", "run"], heads)
        self.assertEqual([("return", "foo", "save", "return foo;")], [(f[0], f[3], f[4], f[5]) for f in found])
        self.assertEqual([], nested)

    def test_lombok_equals_fields_are_read_from_code(self):
        """The class is found in code (not in "This class ..." of a Javadoc); static/transient fields, locals and braces in
        strings do not count; linear in the length of a literal."""
        import time
        src = textwrap.dedent("""\
            package a;
            import lombok.*;
            /**
             * This class represents a customer; see {@link Order}.
             */
            @Entity
            @EqualsAndHashCode(exclude = {"notes"})
            public class Customer {
                private static final long serialVersionUID = 1L;
                private static final String TEMPLATE = "{0} {1";
                final static Logger LOG = null;
                @Id private Long id;
                private transient Object cache;
                private String name = "x}" + "{";
                private String notes = "NOTES";
                private Map<String, List<Long>> scores = new HashMap<>();
                private int count;
                public Long getId() { return id; }
                public int getCount() { int local = 3; return count + local; }
            }
            """)
        self.assertEqual(["name", "scores"], sm._lombok_equals_fields_without_getter(src))
        t = time.perf_counter()
        self.assertEqual(["name", "scores"], sm._lombok_equals_fields_without_getter(src.replace("NOTES", " " * 40000)))
        self.assertLess(time.perf_counter() - t, 2)

    def test_properties_key_full_of_escapes(self):
        """(?:\\\\.|[^=:\\s])+ took 2^n steps on a key of n escapes without a separator."""
        import time
        esc = "\\u00fc" * 40
        pr = Project({"src/main/resources/application.properties": f"a.b=1\n{esc}\nc\\=d=2\nkey\\\\\tvalue\nx = {esc}\n"})
        t = time.perf_counter()
        entries = sm.ConfigFile(pr.root / "src/main/resources/application.properties").entries()
        logical = sm._props_logical_entries(pr["src/main/resources/application.properties"])
        self.assertLess(time.perf_counter() - t, 2)
        self.assertEqual([("a.b", "1"), ("c\\=d", "2"), ("key\\\\", "value"), ("x", esc)], [(e["key"], e["value"]) for e in entries])
        self.assertEqual(["a.b", "c\\=d", "key\\\\", "x"], [e[0] for e in logical])

    def test_many_saves_in_one_method(self):
        """A method that seeds data took the early-persist check cubic time (each statement after a save was tried with
        every variable collected so far) and the fixer one analysis per move - hours for one file. More than 50 moves in a
        file were dropped silently, and an else-if chain of 1000+ branches overflowed the recursion of the statement scan."""
        import time
        filled = "".join(f'        Firma a{i} = new Firma();\n        a{i}.setName("{i}");\n        firmaRepository.save(a{i});\n'
                         for i in range(300))
        late = "".join(f'        Firma b{i} = new Firma();\n        firmaRepository.save(b{i});\n        b{i}.setName("{i}");\n'
                       for i in range(300))
        single = "".join(f"    void m{i}() {{\n        Firma f = new Firma();\n        firmaRepository.save(f);\n        f.setNr({i});\n    }}\n"
                         for i in range(60))
        chain = ("    int k(int x) {\n        if (x == 0) { return 0; }\n"
                 + "".join(f"        else if (x == {i}) {{ return {i}; }}\n" for i in range(1, 1500)) + "        return -1;\n    }\n")
        pr = Project({"src/main/java/a/Seed.java": "package a;\n\nclass Seed {\n    void filled() {\n" + filled + "    }\n"
                      "    void late() {\n" + late + "    }\n" + single + chain + "}\n"})
        t = time.perf_counter()
        self.assertEqual([], sm.analyze_redundant_merges(pr["src/main/java/a/Seed.java"], {"Firma"}, {}, {}))
        changes, todo = sm.fix_early_persists(pr.root)
        self.assertLess(time.perf_counter() - t, 15)
        s = pr["src/main/java/a/Seed.java"]
        self.assertEqual(([], 61), (todo, len(changes)))      # late(): its saves move together; m0..m59: one each
        self.assertIn('a7.setName("7");\n        firmaRepository.save(a7);\n        Firma a8', s)
        self.assertIn('b299.setName("299");\n        firmaRepository.save(b0);\n        firmaRepository.save(b1);\n', s)
        self.assertIn("firmaRepository.save(b299);\n    }\n", s)
        self.assertEqual(60, s.count(");\n        firmaRepository.save(f);\n    }\n"))
        self.assertEqual(([], []), sm.fix_early_persists(pr.root))
        t = time.perf_counter()                       # 20,000 braces never closed: each was matched by walking to the end
        self.assertEqual([], sm.analyze_early_persists("class A {\n  void f() {\n" + "{" * 20000 + "\n    repo.save(x);\n  }\n"))
        self.assertLess(time.perf_counter() - t, 3)

    def test_no_fixer_walks_the_project_once_per_file(self):
        """openjpa_database_platform looked for the config files again for every file that is no Java or XML: a project with
        a frontend never finished. Whatever the number of files, a step walks the tree equally often."""
        def walks(n, run):
            files = {"pom.xml": pom("<dependency><groupId>org.apache.openjpa</groupId><artifactId>openjpa</artifactId><version>3.2.2</version></dependency>"),
                     "src/main/java/a/App.java": "package a;\n@SpringBootApplication\npublic class App { public static void main(String[] a) { SpringApplication.run(App.class, a); } }\n",
                     "src/main/resources/application.properties": "openjpa.Log=none\nspring.jpa.database-platform=org.apache.openjpa.jdbc.sql.DB2Dictionary\n"}
            for i in range(n):
                files.update({f"web/src/app/c{i}.ts": "export class C {}\n", f"web/src/app/c{i}.html": "<p></p>\n", f"src/main/resources/db/v{i}.sql": "select 1;\n",
                              f"src/main/resources/m{i}.properties": "a=b\n", f"src/main/resources/b{i}.xml": "<beans/>\n", f"src/main/resources/application-p{i}.yml": "a: b\n",
                              f"src/main/java/a/E{i}.java": f"package a;\nimport javax.persistence.*;\nimport org.apache.openjpa.persistence.jdbc.Strategy;\n@Entity\npublic class E{i} {{\n    @Id\n"
                              f"    private Long id;\n    @Strategy(\"x.CodeHandler\")\n    private K{i} k;\n    @ManyToOne\n    private E0 e;\n}}\n",
                              f"src/main/java/a/K{i}.java": f"package a;\npublic enum K{i} {{ A }}\n",
                              f"src/main/java/a/S{i}.java": f"package a;\n@Service\npublic class S{i} {{\n    EntityManager em;\n    void a(E{i} e) {{\n        em.persist(e);\n        em.remove(e);\n    }}\n}}\n"})
            pr = Project(files)
            self.addCleanup(pr.close)
            count, orig = [0], sm.walk

            def walk(root):
                count[0] += 1
                return orig(root)
            with unittest.mock.patch.object(sm, "walk", walk):
                run(pr.root)
            return count[0]
        for name, run in (("OpenJPA stage", sm.migrate_openjpa), ("Boot 3.5", lambda r: sm.run_fixers(r, 17, "3.5")), ("Boot 4", lambda r: sm.run_fixers(r, 17, "4.0"))):
            few, many = walks(3, run), walks(30, run)
            self.assertLess(many - few, 27, f"{name}: {few} walks with 3 files of each kind, {many} with 30")

    def test_shortcuts_of_the_early_persist_check_change_nothing(self):
        """The check answers for a statement from the names it mentions and stops scanning a block where none is
        mentioned any more. Code that does not compile can break that: the '}' of the do block below is commented out, so
        its body runs on into the next method. Those statements take the long way - the same findings as without the
        shortcuts (found by comparing random methods with the version before them)."""
        from unittest import mock
        src = ("class S {\n"
               "        this.repo.saveAll(list);\n"
               "        firmaRepository.save(b);\n"
               '        do { // service.save(x$y); validateIt(x$y); c.setName("x3"); } while (c.next());\n'
               "    }\n"
               "    void m1() {\n"
               "        list.add(c);\n"
               "        synchronized (this) { if (d.isOk()) { b = cache.save(a); } else { list.forEach(f -> f.setName(\"a\")); }"
               " c = service.save(a); b.setOther(make(d)); }\n")
        found = sm.analyze_early_persists(src)
        with mock.patch.object(sm._Statements, "sound", lambda self, s, e: False):        # no statement taken as sound
            self.assertEqual(found, sm.analyze_early_persists(src))
        self.assertEqual("list is filled further after: b passed on: b = cache.save(a);", found[0][5])
        with mock.patch.object(sm._Statements, "sound", lambda self, s, e: True):         # what the shortcut alone says
            self.assertNotEqual(found, sm.analyze_early_persists(src))
        st = sm._Statements(sm.java_code_mask(src))
        do = src.index("do {")
        self.assertFalse(st.sound(do, sm._statement_end(st.mask, do, len(src))))
        ok = sm.java_code_mask("void f() { if (a) { b.setX(1); } else if (c) d(); else { try { e(); } catch (X x) { } } }")
        self.assertTrue(sm._Statements(ok).sound(ok.index("if"), len(ok) - 2))

        # A save wired to an earlier one goes on as the earlier save's scan: that part is not scanned again. Random
        # methods of saves, fills, references to earlier entities, reads and calls: the same findings either way.
        import random
        scan = sm._persist_scan
        for seed in range(60):
            rnd, lines, made = random.Random(seed), [], []
            for i in range(rnd.randint(5, 40)):
                a = f"a{i}"
                pick = [f"Firma {a} = new Firma();", f'{a}.setName("{i}");', f"firmaRepository.save({a});"]
                rnd.shuffle(pick)
                pick.insert(0, pick.pop(pick.index(f"Firma {a} = new Firma();")))
                if made:
                    pick.insert(rnd.randint(1, 3), rnd.choice([f"{a}.setParent({rnd.choice(made)});",
                                                               f"{rnd.choice(made)}.setOther({a});",
                                                               f"check({rnd.choice(made)}.getId());",
                                                               f"service.fill({rnd.choice(made)});",
                                                               f"firmaRepository.saveAndFlush({rnd.choice(made)});",
                                                               f"List<Firma> l{i} = firmaRepository.findAll();",
                                                               f"{rnd.choice(made)}.setNr({i});"]))
                lines += pick
                made.append(a)
            src = "class S {\n    void m() {\n" + "".join(f"        {x}\n" for x in lines) + "    }\n}\n"
            found = sm.analyze_early_persists(src)
            with mock.patch.object(sm, "_persist_scan", lambda *a: scan(*a[:-1], {})):    # every save scanned alone
                self.assertEqual(found, sm.analyze_early_persists(src), src)
        import time
        chain = "".join(f'        Firma a{i} = new Firma();\n        a{i}.setName("{i}");\n'
                        + (f"        a{i}.setParent(a{i - 1});\n" if i else "") + f"        firmaRepository.save(a{i});\n"
                        for i in range(2000))
        t = time.perf_counter()                       # each entity refers to the one before: a scan to the end per save
        self.assertEqual([], sm.analyze_early_persists("class S {\n    void m() {\n" + chain + "    }\n}\n"))
        self.assertLess(time.perf_counter() - t, 8)

    def test_entity_model_reads_each_file_once(self):
        """The entity model scanned a whole file for fields once per class declared in it: one file of 400 entity classes
        took 19 s, and six fixers build the model in every step. A file is now scanned once (same results)."""
        import time
        many = "".join(f'@Entity(name = "E{i}")\nclass C{i} extends Base {{\n    @Id\n    private Long id{i};\n'
                       f'    @Temporal(TemporalType.DATE)\n    private Date d{i};\n}}\n' for i in range(1500))
        pr = Project({"src/main/java/a/Many.java": "package a;\n\nimport javax.persistence.*;\n\n" + many,
                      "src/main/java/a/Base.java": "package a;\n@MappedSuperclass\nabstract class Base { @Id private Long id; }\n",
                      "src/main/java/a/One.java": "package a;\n@Entity\nclass One { @Id private Long key; private String name; }\n",
                      "src/main/java/a/Two.java": "package a;\n@Entity\nclass One { private Integer extra; }\n",
                      "src/main/java/a/Pk.java": "package a;\n@Entity\nclass Pk { @EmbeddedId private PkId pk; }\n",
                      "src/main/java/a/Comp.java": "package a;\n@Entity\nclass Comp { @Id private Long a; @Id private Long b; }\n"})
        t = time.perf_counter()
        model = sm.EntityModel(pr.root)
        self.assertLess(time.perf_counter() - t, 5)            # 26 s before
        self.assertEqual(("C7", "Base"), (model.entity["E7"], model.parent["C7"]))
        self.assertEqual(("Date", "DATE"), model.field("C7", "d7"))
        self.assertEqual(("Long", None), model.field("C7", "id"))           # inherited
        self.assertEqual(["extra", "key", "name"], sorted(model.fields["One"]))   # one name in two files: fields of both
        self.assertEqual(("key", "id", None, None),
                         (model.id_of("One"), model.id_of("Base"), model.id_of("Pk"), model.id_of("Comp")))
        pr.close()

    def test_a_failing_fix_is_reported_not_fatal(self):
        pr = Project({"pom.xml": "<project/>", "src/main/java/a/A.java": "class A {}"})
        log_dir = Path(tempfile.mkdtemp())

        def fix_boom(root: Path) -> "tuple[list[str], list[str]]":
            for p in sm.java_sources(root):
                raise KeyError("x")
            return [], []
        fix_boom.__annotations__["return"] = "tuple[list[str], list[str]]"
        guarded = sm._isolated(fix_boom, True)
        old_dir, sm.STRICT_FIXERS, sm._STALL["dir"] = sm._STALL["dir"], False, log_dir
        n = len(sm.FIXER_ERRORS)
        try:
            (changes, todo), out = self.quiet(guarded, pr.root)
        finally:
            sm.STRICT_FIXERS, sm._STALL["dir"] = True, old_dir
        self.assertEqual([], changes)
        self.assertEqual(1, len(todo))
        self.assertIn("fix_boom stopped at src/main/java/a/A.java (KeyError: 'x' in fix_boom:", todo[0])
        self.assertIn("[warn] internal error", out)
        self.assertEqual(todo, sm.FIXER_ERRORS[n:])
        self.assertIn("KeyError", (log_dir / "fixer-errors.log").read_text())
        del sm.FIXER_ERRORS[n:]
        with self.assertRaises(KeyError):                                 # STRICT_FIXERS: the exception itself
            guarded(pr.root)
        wrapped = [n for n, f in vars(sm).items() if n.startswith(sm._FIXER_PREFIXES) and hasattr(f, "__wrapped__")]
        self.assertGreater(len(wrapped), 80)
        self.assertIn("fix_early_persists", wrapped)
        self.assertIn("cm_legacy_oauth2", wrapped)
        pr.close()

    def test_resource_server_that_cannot_be_read_is_left_alone(self):
        """Fuzzing: a cut-off class (no `class X {`, or a configure body without its closing brace) crashed the codemod."""
        head = textwrap.dedent("""\
            package a;
            import org.springframework.security.oauth2.config.annotation.web.configuration.EnableResourceServer;
            import org.springframework.security.oauth2.config.annotation.web.configuration.ResourceServerConfigurerAdapter;
            @EnableResourceServer
            public class Rs extends ResourceServerConfigurerAdapter""")
        for text in (head + "\n", head + " {\n    @Override\n    public void configure(HttpSecurity http) throws Exception {\n"
                                         "        http.authorizeRequests().anyRequest().authenticated();\n"):
            pr = Project({"pom.xml": "<project/>", "src/main/java/a/Rs.java": text})
            (changes, todo), _ = self.quiet(sm.cm_legacy_oauth2, pr.root)
            self.assertEqual(text, (pr.root / "src/main/java/a/Rs.java").read_text())
            self.assertTrue(any("ResourceServerConfigurerAdapter not converted" in t for t in todo), todo)
            pr.close()

    def test_original_openjpa_settings_with_few_git_calls(self):
        """One `git show` per file of the pre-migration commit took minutes on large projects (more on Windows)."""
        import subprocess
        files = {"pom.xml": "<project/>",
                 "src/main/resources/application.properties": "openjpa.jdbc.DBDictionary=db2(batchLimit=100)\n",
                 "src/main/java/a/Cfg.java": 'class Cfg { void m(java.util.Map p) { p.put("openjpa.DataCache", "true"); } }\n',
                 "src/test/resources/application.properties": "openjpa.Log=SQL=TRACE\n"}
        files.update({f"src/main/resources/other{i}.properties": f"k{i}=v\n" for i in range(40)})
        pr = Project(files)
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=pr.root, capture_output=True)
        g("init", "-q"); g("add", "-A"); g("commit", "-qm", "base")
        (pr.root / "src/main/resources/application.properties").write_text("hibernate.dialect=x\n")
        (pr.root / "src/main/java/a/Cfg.java").write_text("class Cfg {}\n")
        g("commit", "-qam", "chore(migration): stage 1b")
        calls, real = [], sm.git_run
        sm.git_run = lambda root, *a: calls.append(a) or real(root, *a)
        try:
            got = sm.original_openjpa_settings(pr.root)
            again = sm.original_openjpa_settings(pr.root)
        finally:
            sm.git_run = real
        self.assertEqual({"openjpa.jdbc.DBDictionary": "db2(batchLimit=100)", "openjpa.DataCache": "true"}, got)
        self.assertEqual(got, again)
        self.assertLessEqual(len([c for c in calls if "show" in c]), 2)   # the two files with openjpa.*, read once
        self.assertLessEqual(len(calls), 10)
        pr.close()


class ReferenceIdTest(unittest.TestCase):
    """Queries by the id of a reference: OpenJPA uses the foreign key column, Hibernate joins a reference that may be missing."""
    B = "src/main/java/a/"
    CUST = ("package a;\nimport javax.persistence.*;\n@Entity\npublic class Cust {\n    @Id @Column(name = \"CUST_NO\") private Long id;\n"
            "    private String name;\n    public Long getId() { return id; }\n}\n")
    ORD = """package a;
import javax.persistence.*;
@Entity
public class Ord {
    @Id private Long id;
    private String no;
    @ManyToOne
    @JoinColumn(name = "C_NO")
    private Cust cust;
    @ManyToOne(optional = false)
    private Cust payer;
    public Cust getCust() { return cust; }
}
"""
    REPO = """package a;
import java.util.*;
import org.springframework.data.jpa.repository.*;
public interface OrdRepository extends JpaRepository<Ord, Long> {
%s}
"""
    DAO = """package a;
import java.util.*;
import javax.persistence.*;
import javax.persistence.criteria.*;
import org.springframework.data.domain.Sort;
public class Dao {
    private EntityManager em;
    private OrdRepository ords;
%s}
"""
    CRITERIA = ("    List<%s> c(Long id) {\n        CriteriaBuilder cb = em.getCriteriaBuilder();\n        CriteriaQuery<%s> cq = cb.createQuery(%s.class);\n"
                "        Root<Ord> r = cq.from(Ord.class);\n        %s\n        return em.createQuery(cq).getResultList();\n    }\n")
    INTEGRATOR = "package a;\npublic class OpenJpaSemanticsIntegrator { void x(ManyToOne m) { m.setIgnoreNotFound(true); } }\n"

    def fix(self, *fixers, repo="", dao="", missing=True, ord=ORD, **extra):
        files = {"pom.xml": pom(), self.B + "Cust.java": self.CUST, self.B + "Ord.java": ord, self.B + "OrdRepository.java": self.REPO % repo,
                 self.B + "Dao.java": self.DAO % dao, **{self.B + k + ".java": v for k, v in extra.items()}}
        if missing:
            files[self.B + "OpenJpaSemanticsIntegrator.java"] = self.INTEGRATOR
        pr = Project(files)
        self.addCleanup(pr.close)
        for f in fixers:
            f(pr.root)
        for f in fixers:
            self.assertEqual([], f(pr.root)[0])
        return pr[self.B + "Ord.java"], pr[self.B + "OrdRepository.java"], pr[self.B + "Dao.java"], pr

    def query(self, q, *fixers, missing=True):
        o, r, _, _ = self.fix(*fixers, repo=f'    @Query("{q}")\n    List<Object> q();\n', missing=missing)
        return re.search(r'@Query\("(.*)"\)', r).group(1), o

    def test_conditions_use_the_key_column(self):
        for q, expected in {
            "select o from Ord o where o.cust.id = :id order by o.cust.id": "select o from Ord o where o.custId = :id order by o.custId",
            "select o from Ord o where o.cust is null": "select o from Ord o where o.custId is null",
            "delete from Ord o where o.cust.id in (1, 2)": "delete from Ord o where o.custId in (1, 2)",
            "select c from Cust c where exists (select o from Ord o where o.cust.id = c.id)":
                "select c from Cust c where exists (select o from Ord o where o.custId = c.id)",
            "select o from Ord o where o.cust.name = 'x.cust.id'": None,
        }.items():
            got, o = self.query(q, sm.fix_reference_keys)
            self.assertEqual(expected or q, got)
            self.assertEqual(bool(expected), '@Column(name = "C_NO", insertable = false, updatable = false)\n    private Long custId;' in o)
            self.assertNotIn("payerId", o)
            self.assertEqual(q, self.query(q, sm.fix_reference_keys, missing=False)[0])

    def test_a_selected_id_joins_the_reference(self):
        for q, expected in {
            "select o.cust.id from Ord o": "select o_cust.id from Ord o join o.cust o_cust",
            "select o.cust.id, count(o) from Ord o where o.no = 'a' group by o.cust.id":
                "select o_cust.id, count(o) from Ord o join o.cust o_cust where o.no = 'a' group by o_cust.id",
            "select c from Cust c where c.id not in (select o.cust.id from Ord o)":
                "select c from Cust c where c.id not in (select o_cust.id from Ord o join o.cust o_cust)",
            "select c from Cust c where c.id in (select o.cust.id from Ord o)": None,          # null changes nothing there
            "select o.payer.id from Ord o": None,                                              # mandatory
            "select o.cust.id from Ord o where o.cust.id = 5": None,
            "select max(o.cust.id) from Ord o": None,
            "select o.cust.id from Ord o join o.cust c": None,
            "select o.no from Ord o": None,
        }.items():
            got, o = self.query(q, sm.fix_projected_keys, missing=False)
            self.assertEqual(expected or q, got)
            self.assertNotIn("custId", o)
        got, _ = self.query("select o.cust.id from Ord o left join o.cust c", sm.fix_projected_keys)      # Hibernate would reuse the left join
        self.assertEqual("select o_cust.id from Ord o left join o.cust c join o.cust o_cust", got)
        self.assertEqual("select o.cust.id from Ord o", self.query("select o.cust.id from Ord o", sm.fix_projected_keys)[0])

    def test_criteria_and_sort(self):
        where = self.CRITERIA % (("Ord",) * 3 + ('cq.select(r).where(cb.equal(r.get("cust").get("id"), id));',))
        _, _, d, _ = self.fix(sm.fix_reference_keys, dao=where + '    List<Ord> e() { return ords.findAll(Sort.by("cust.id")); }\n')
        self.assertIn('cb.equal(r.get("custId"), id)', d)
        self.assertIn('Sort.by("custId")', d)
        for stmt, expected in {
            'cq.select(r.get("cust").<Long>get("id"));': 'cq.select(r.join("cust").<Long>get("id"));',
            'cq.select(cb.countDistinct(r.get("cust").get("id")));': 'cq.select(cb.countDistinct(r.join("cust").get("id")));',
            'Expression<Long> k = r.get("cust").get("id"); cq.multiselect(k, cb.count(r)).groupBy(k);':
                'Expression<Long> k = r.join("cust").get("id"); cq.multiselect(k, cb.count(r)).groupBy(k);',
            'Path<Long> k = r.get("cust").get("id"); cq.select(cb.count(r)).where(cb.equal(k, 7L));': None,
            'cq.select(r.get("payer").<Long>get("id"));': None,
            'cq.select(r.get("cust").<Long>get("other"));': None,
        }.items():
            _, _, d, _ = self.fix(sm.fix_projected_keys, dao=self.CRITERIA % (("Long",) * 3 + (stmt,)), missing=False)
            self.assertIn(expected or stmt, d)

    def test_derived_queries(self):
        _, r, _, _ = self.fix(sm.fix_reference_keys, repo="    long countByCust_Id(Long id);\n    List<Ord> findByCustIdOrderByNo(Long id);\n"
                                                          "    List<Ord> findByCustName(String n);\n")
        self.assertIn("default long countByCust_Id(Long id) {\n        return countByCustId(id);\n    }", r)
        self.assertIn("    List<Ord> findByCustIdOrderByNo(Long id);", r)                  # finds the new attribute by itself
        self.assertIn("    List<Ord> findByCustName(String n);", r)

    def test_delete_by_the_id_of_a_parent_that_is_gone(self):
        o, _, _, _ = self.fix(sm.fix_reference_keys, repo="    void deleteByCustId(Long id);\n", missing=False)
        self.assertIn("private Long custId;", o)
        for repo in ("    List<Ord> findByCustId(Long id);\n", "    void deleteByNo(String no);\n",
                     '    @Modifying @Query("delete from Ord o where o.cust.id = ?1")\n    void deleteByCustId(Long id);\n'):
            self.assertEqual(self.ORD, self.fix(sm.fix_reference_keys, repo=repo, missing=False)[0])

    def test_entity_comparisons(self):
        F = (sm.fix_reference_keys, sm.fix_projected_keys, sm.fix_reference_comparisons)
        repo = ('    @Query("select o from Ord o where o.cust = :c")\n    List<Ord> ofCust(@Param("c") Cust c);\n'
                '    @Query("select o from Ord o where o.cust in :cs")\n    List<Ord> ofCusts(@Param("cs") Collection<Cust> cs);\n'
                "    List<Ord> findByCust(Cust c);\n    List<Ord> findByCustIsNull();\n")
        q = '    List<Ord> %s { return em.createQuery("select o from Ord o where o.cust = :c", Ord.class).setParameter("c", %s).getResultList(); }\n'
        dao = q % ("a(Cust x)", "x") + q % ("b(Long id)", "em.getReference(Cust.class, id)")
        _, r, d, _ = self.fix(*F, repo=repo, dao=dao)
        self.assertIn("where o.custId = :#{#c?.id}", r)
        self.assertIn("where o.custId in :#{#cs?.![id]}", r)
        self.assertIn("return findByCustId(c == null ? null : c.getId());", r)
        self.assertIn('o.custId = :c", Ord.class).setParameter("c", x == null ? null : x.getId())', d)
        self.assertIn('o.custId = :c", Ord.class).setParameter("c", id)', d)
        self.assertIn("return findByCustIdIsNull();", r)
        unknown = q % ("c(Object o)", "o")
        _, _, d, pr = self.fix(*F, dao=unknown)
        self.assertIn(unknown, d)
        self.assertIn("compare the id (`o.custId`)", sm.fix_reference_comparisons(pr.root)[1][0])
        _, r2, d2, _ = self.fix(*F, repo=repo, dao=dao, missing=False)
        self.assertEqual((self.REPO % repo, self.DAO % dao), (r2, d2))

    def test_null_reference_finders_with_not_found(self):
        ord_ = self.ORD.replace("    @ManyToOne\n    @JoinColumn", "    @ManyToOne\n    @NotFound(action = NotFoundAction.IGNORE)\n    @JoinColumn")
        repo = "    List<Ord> findByCustIdIsNull();\n    List<Ord> findByPayerIdIsNull();\n"
        _, r, _, _ = self.fix(sm.fix_null_reference_finders, repo=repo, ord=ord_, missing=False)
        self.assertNotIn("    List<Ord> findByCustIdIsNull();", r)
        self.assertIn("findByCustIsNull()", r)
        self.assertIn("    List<Ord> findByPayerIdIsNull();", r)
        self.assertEqual(self.REPO % repo, self.fix(sm.fix_null_reference_finders, repo=repo, missing=False)[1])

    def test_generated_listener_for_removed_references(self):
        for line in ("2.7", "3.5", "4.0"):
            pr = Project({"pom.xml": pom(), self.B + "Cust.java": self.CUST, self.B + "Ord.java": self.ORD})
            self.addCleanup(pr.close)
            sm.fix_openjpa_semantics(pr.root, line, "null", compat="listeners")
            d = {p.name: p.read_text() for p in pr.root.rglob("OpenJpa*.java")}
            listener = d["OpenJpaRemovedReferencesListener.java"]
            self.assertNotRegex(listener, r"\{\w+\}|\{\{")                                  # no placeholder left
            self.assertEqual(line == "3.5", "onAutoPreFlush(EventSource" in listener)
            self.assertEqual(line == "4.0", "PreFlushEventListener" in listener)
            integrator = d["OpenJpaSemanticsIntegrator.java"]
            self.assertIn("OpenJpaRemovedReferencesListener", integrator)
            self.assertIn("setDynamicUpdate(true)", integrator)
            self.assertIn("disableCreation()", integrator)

    def test_the_key_attribute_fits_the_class(self):
        Q = '    @Query("select o from Ord o where o.cust.id = 1")\n    List<Ord> q();\n'
        run = lambda ord: self.fix(sm.fix_reference_keys, repo=Q, ord=ord)
        mapped = self.ORD.replace("    private String no;\n", '    private String no;\n    @Column(name = "c_no", insertable = false, updatable = false)\n    private Long custNo;\n')
        o, r, _, _ = run(mapped)
        self.assertEqual(mapped, o)                                                         # the class has the column already
        self.assertIn("where o.custNo = 1", r)
        lombok = self.ORD.replace("import javax.persistence.*;", "import javax.persistence.*;\nimport lombok.*;").replace("@Entity", "@Entity\n@Data")
        o = run(lombok)[0]
        for a in ("@Getter(AccessLevel.NONE)", "@Setter(AccessLevel.NONE)", "@ToString.Exclude", "@EqualsAndHashCode.Exclude"):
            self.assertIn(a, o)
        built = lombok.replace("@Data", "@Data\n@AllArgsConstructor")                       # one more field, one more argument
        o, r, _, _ = self.fix(sm.fix_reference_keys, repo=Q, ord=built, dao='    Ord n() { return new Ord(1L, "a", null, null); }\n')
        self.assertEqual((built, True), (o, "o.cust.id = 1" in r))
        getters = """package a;
import javax.persistence.*;
@Entity
public class Ord {
    private Long id;
    private Cust cust;
    @Id
    public Long getId() { return id; }
    public void setId(Long i) { id = i; }
    @ManyToOne
    @JoinColumn(name = "C_NO")
    public Cust getCust() { return cust; }
    public void setCust(Cust c) { cust = c; }
}
"""
        o, r, _, _ = run(getters)
        self.assertIn('@Access(AccessType.FIELD)\n    @Column(name = "C_NO", insertable = false, updatable = false)\n    private Long custId;', o)
        self.assertIn("o.custId = 1", r)


class SpringLevelTest(unittest.TestCase):
    """Differences that come from Spring with the other provider: exceptions, read-only transactions, repositories."""
    B = "src/main/java/a/"
    ENTITY = ("package a;\nimport java.util.Date;\nimport javax.persistence.*;\n@Entity\npublic class Ord {\n    @Id private Long id;\n    private String name;\n"
              "    @Temporal(TemporalType.DATE) private Date placed;\n    @ManyToOne private Ord prev;\n"
              "    public Long getId() { return id; }\n    public String getName() { return name; }\n    public void setName(String n) { name = n; }\n"
              "    public Ord getPrev() { return prev; }\n}\n")

    def fix(self, fixer, svc="", repo="", head="", **extra):
        svc = f"package a;\nimport java.util.*;\n{head}public class Svc {{\n    private OrdRepository repo;\n    private Other other;\n    private EntityManager em;\n{svc}}}\n"
        pr = Project({"pom.xml": pom(), self.B + "Ord.java": self.ENTITY, self.B + "Svc.java": svc,
                      self.B + "OrdRepository.java": "package a;\nimport java.util.*;\npublic interface OrdRepository extends JpaRepository<Ord, Long> {\n" + repo + "}\n",
                      **{self.B + k + ".java": v for k, v in extra.items()}})
        self.addCleanup(pr.close)
        changes, todo = fixer(pr.root)
        self.assertEqual([], fixer(pr.root)[0])
        return pr[self.B + "Svc.java"], pr[self.B + "OrdRepository.java"], todo, pr

    def test_jpa_system_exception(self):
        s, _, _, _ = self.fix(sm.fix_spring_exceptions, "    void a() { try { repo.flush(); } catch (JpaSystemException e) { log(e); } }\n")
        self.assertIn("catch (JpaSystemException | DataIntegrityViolationException e)", s)
        self.assertIn("import org.springframework.dao.DataIntegrityViolationException;", s)
        for body in ("try { x(); } catch (DataIntegrityViolationException e) { log(e); } catch (JpaSystemException e) { log(e); }",
                     "try { x(); } catch (JpaSystemException e) { log(e); } catch (DataIntegrityViolationException e) { log(e); }"):
            s, _, _, _ = self.fix(sm.fix_spring_exceptions, f"    void a() {{ {body} }}\n")
            self.assertIn(body, s)                                                          # has a handler of its own

    def test_jpa_system_exception_handlers(self):
        adv = ("package a;\npublic class Adv {\n    @ExceptionHandler(%s)\n    @ResponseStatus(HttpStatus.CONFLICT)\n"
               "    public ResponseEntity<String> bad(JpaSystemException e, WebRequest r) { return body(e.getMessage()); }\n%s}\n")
        out = self.fix(sm.fix_spring_exceptions, Adv=adv % ("JpaSystemException.class", ""))[3][self.B + "Adv.java"]
        self.assertIn("@ExceptionHandler({JpaSystemException.class, DataIntegrityViolationException.class})", out)
        self.assertIn("bad(DataAccessException e, WebRequest r)", out)
        out = self.fix(sm.fix_spring_exceptions, Adv=adv % ("{A.class, JpaSystemException.class}", ""))[3][self.B + "Adv.java"]
        self.assertIn("@ExceptionHandler({A.class, JpaSystemException.class, DataIntegrityViolationException.class})", out)
        own = adv % ("JpaSystemException.class", "    @ExceptionHandler(DataIntegrityViolationException.class)\n    public void dup() {}\n")
        self.assertEqual(own, self.fix(sm.fix_spring_exceptions, Adv=own)[3][self.B + "Adv.java"])

    def test_sql_exception_in_the_causes(self):
        body = ("    int a() {\n        try { repo.flush(); } catch (%s e) {\n            if (e.getCause().getCause() instanceof SQLException) {\n"
                "                return ((SQLException) e.getCause().getCause()).getErrorCode();\n            }\n        }\n        return 0;\n    }\n")
        s, _, _, _ = self.fix(sm.fix_spring_exceptions, body % "DataIntegrityViolationException")
        self.assertIn("if (NestedExceptionUtils.getMostSpecificCause(e) instanceof SQLException) {", s)
        self.assertIn("((SQLException) NestedExceptionUtils.getMostSpecificCause(e)).getErrorCode()", s)
        self.assertIn("import org.springframework.core.NestedExceptionUtils;", s)
        s, _, _, _ = self.fix(sm.fix_spring_exceptions, body % "IOException")
        self.assertIn(body % "IOException", s)

    def test_delete_of_a_missing_row(self):
        body = ("    void a(Long id) {\n        try {\n            %s.deleteById(id);\n        } catch (%s e) {\n            throw new NotFound();\n        }\n    }\n"
                "    void b(Long id) { repo.deleteById(id); }\n")
        s, _, _, _ = self.fix(sm.fix_delete_missing, body % ("repo", "EmptyResultDataAccessException"))
        self.assertIn('            if (!repo.existsById(id)) {\n                throw new EmptyResultDataAccessException("No row with id " + id + " exists", 1);\n'
                      "            }\n            repo.deleteById(id);\n", s)
        self.assertIn("void b(Long id) { repo.deleteById(id); }", s)
        for args in (("other", "EmptyResultDataAccessException"), ("repo", "IllegalStateException")):
            self.assertIn(body % args, self.fix(sm.fix_delete_missing, body % args)[0])
        s, _, _, _ = self.fix(sm.fix_delete_missing, body % ("repo", "IllegalStateException"),
                              Adv="package a;\npublic class Adv { @ExceptionHandler(EmptyResultDataAccessException.class) void x() {} }\n")
        self.assertEqual(2, s.count("existsById(id)"))                                      # a handler for all controllers

    def test_read_only_transactions(self):
        body = ("    public String name(Long id) { return repo.findById(id).get().getName(); }\n"
                "    public void rename(Long id, String n) {\n        Ord o = repo.findById(id).get();\n        o.setName(n);\n    }\n")
        head = ("import org.springframework.stereotype.Service;\nimport org.springframework.transaction.annotation.Transactional;\n"
                "@Service\n@Transactional(readOnly = true)\n")
        s, _, _, _ = self.fix(sm.fix_read_only_transactions, body, head=head)
        self.assertIn("@Transactional\n    public void rename(", s)
        self.assertIn("@Transactional(readOnly = true)\npublic class Svc", s)
        self.assertNotIn("@Transactional\n    public String name", s)

    def test_repository_rows_are_not_dropped(self):
        _, r, _, _ = self.fix(sm.fix_dropped_duplicates, repo='    @Query("select o.prev from Ord o")\n    List<Ord> prevs();\n\n'
                                                              '    @Query("select o from Ord o")\n    List<Ord> every();\n')
        self.assertRegex(r, r"default List<Ord> prevs\(\) \{")
        self.assertIn("Stream<Ord> ", r)
        self.assertIn('    @Query("select o from Ord o")\n    List<Ord> every();\n', r)

    def test_dates_in_query_results(self):
        dto = ("package a;\nimport java.util.Date;\npublic class Dto {\n    private final Date placed;\n    public Dto(Date placed) {\n"
               "        this.placed = placed;\n    }\n}\n")
        _, _, _, pr = self.fix(sm.fix_projected_dates, '    List<Dto> d() { return em.createQuery("select new a.Dto(o.placed) from Ord o", Dto.class).getResultList(); }\n', Dto=dto)
        self.assertIn("placed == null ? null : new Date(placed.getTime())", pr[self.B + "Dto.java"])
        _, _, _, pr = self.fix(sm.fix_projected_dates, '    List<Ord> d() { return em.createQuery("select o from Ord o", Ord.class).getResultList(); }\n', Dto=dto)
        self.assertEqual(dto, pr[self.B + "Dto.java"])


class BothProvidersTest(unittest.TestCase):
    """Projects that already run OpenJPA by default and Hibernate behind a profile, and the classes written for OpenJPA."""
    J, R, T = "src/main/java/a/", "src/main/resources/", "src/test/java/a/"

    CONFIG = """\
        package a;
        import org.springframework.context.annotation.Bean;
        import org.springframework.context.annotation.Configuration;
        import org.springframework.context.annotation.Profile;
        import org.springframework.orm.jpa.vendor.HibernateJpaVendorAdapter;
        public class JpaConfig {
            /** OpenJPA is the default. */
            @Configuration
            @Profile("!" + Profiles.HIBERNATE)
            static class OpenJpaPart {
                @Bean MyOpenJpaVendorAdapter adapter() { return new MyOpenJpaVendorAdapter(); }
            }

            @Configuration
            @Profile(Profiles.HIBERNATE)
            static class HibernatePart {
                @Bean HibernateJpaVendorAdapter adapter() { return new HibernateJpaVendorAdapter(); }
            }

            @Profile("batch") @Bean Object other() { return 1; }
        }
        """
    PROFILES = 'package a;\npublic final class Profiles {\n    public static final String HIBERNATE = "hibernate";\n}\n'

    def project(self, **more):
        files = {self.J + "JpaConfig.java": self.CONFIG, self.J + "Profiles.java": self.PROFILES,
                 self.R + "application.properties": "maps.base={hibernate.format_sql=false|openjpa.Log=none}\nserver.port=1\n",
                 self.R + "application-local.properties": "maps.additional=hibernate.show_sql=true|a.b=c\n",
                 self.R + "application-hibernate.properties": "maps.additional=hibernate.dialect=a.Missing|\\\nhibernate.format_sql=true|x.y=z\n"
                                                              "app.name=demo\nlogging.level.org.hibernate.SQL=debug\n"}
        files.update(more)
        return Project(files)

    def test_profile_switch_is_collapsed(self):
        pr = self.project(**{self.T + "StartTest.java": 'package a;\n@ActiveProfiles({"dev", Profiles.HIBERNATE})\nclass StartTest {}\n'})
        changes, todo = sm.collapse_provider_profiles(pr.root)
        s = pr[self.J + "JpaConfig.java"]
        self.assertNotIn("OpenJpa", s)
        self.assertNotIn("OpenJPA is the default", s)
        self.assertIn("    @Configuration\n    static class HibernatePart {", s)
        self.assertIn('@Profile("batch") @Bean Object other()', s)
        self.assertFalse(pr.exists(self.R + "application-hibernate.properties"))
        c = sm.ConfigFile(pr.root / (self.R + "application.properties"))
        # into the map that the other profile files do not replace; the class that does not exist and the SQL log stay behind
        self.assertEqual("{openjpa.Log=none|hibernate.format_sql=true|x.y=z}", c.get("maps.base"))
        self.assertEqual("demo", c.get("app.name"))
        self.assertIsNone(c.get("logging.level.org.hibernate.SQL"))
        self.assertIn('@ActiveProfiles("dev")', pr[self.T + "StartTest.java"])
        self.assertEqual([], todo)
        self.assertEqual(([], []), sm.collapse_provider_profiles(pr.root))

    def test_other_profiles_stay(self):
        java = self.CONFIG.replace("Profiles.HIBERNATE", '"cloud"').replace("OpenJpa", "Local").replace("OpenJPA", "Local")
        pr = self.project(**{self.J + "JpaConfig.java": java})
        before = pr[self.J + "JpaConfig.java"]
        self.assertEqual(([], []), sm.collapse_provider_profiles(pr.root))
        self.assertEqual(before, pr[self.J + "JpaConfig.java"])

    def test_presence_checks_and_dead_helpers(self):
        pr = Project({self.J + "Detacher.java": """\
            package a;
            import org.apache.openjpa.persistence.OpenJPAEntityManager;
            public class Detacher {
                Object detach(EntityManager em, Object o) {
                    if (JpaUtil.isHibernate(em)) {
                        if (o == null) {
                            em.clear();
                        } else {
                            em.detach(o);
                        }
                        return o;
                    }
                    Object copy = OpenJpaAccess.copy(em, o);
                    return copy != null ? copy : o;
                }

                static final class OpenJpaAccess {
                    private static final boolean PRESENT = present();

                    private static boolean present() {
                        try {
                            Class.forName("org.apache.openjpa.kernel.Broker");
                            return true;
                        } catch (Throwable t) {
                            return false;
                        }
                    }

                    static Object copy(EntityManager em, Object o) {
                        if (!PRESENT) {
                            return null;
                        }
                        return ((OpenJPAEntityManager) em).detachCopy(o);
                    }
                }
            }
            """})
        sm.fix_provider_branches(pr.root)
        sm.fix_openjpa_presence_checks(pr.root)
        s = pr[self.J + "Detacher.java"]
        self.assertNotRegex(s, "(?i)openjpa")
        self.assertIn("em.detach(o);", s)
        self.assertEqual(1, s.count("return o;"))

    def test_settings_read_in_code_are_off(self):
        pr = Project({self.J + "Cfg.java": """\
            package a;
            class Cfg {
                void x(Map<String, Object> m) {
                    boolean own = Boolean.parseBoolean(String.valueOf(m.getOrDefault("openjpa.UseOwnConnection", Boolean.FALSE)));
                    if (!own) {
                        factory.setDataSource(ds);
                    }
                }
            }
            """})
        sm.fix_openjpa_presence_checks(pr.root)
        s = pr[self.J + "Cfg.java"]
        self.assertNotIn("own", s)
        self.assertIn("        factory.setDataSource(ds);\n", s)

    ENTITY = """\
        package a;
        import javax.persistence.*;
        import org.apache.openjpa.persistence.jdbc.Strategy;
        @Entity public class Person {
            @Strategy("lib.CodeHandler")
            @Enumerated(EnumType.STRING)
            @Column(name = "KIND")
            private Kind kind;
        }
        """

    def test_enum_strategy(self):
        pr = Project({self.J + "Person.java": self.ENTITY,
                      self.J + "Kind.java": "package a;\npublic enum Kind {\n    A(1);\n    final int c;\n    Kind(int c) { this.c = c; }\n"
                                            "    public int getCode() { return c; }\n}\n"})
        _, todo = sm.fix_openjpa_enum_strategies(pr.root)
        s = pr[self.J + "Person.java"]
        self.assertIn("@Convert(converter = KindConverter.class)", s)
        self.assertNotIn("Enumerated", s)
        self.assertNotIn("openjpa", s)
        self.assertIn("AttributeConverter<Kind, Integer>", pr[self.J + "KindConverter.java"])
        self.assertEqual(1, len(todo))                    # the handler is in a library: what it stored is an assumption

    def test_enum_strategy_that_stores_the_name(self):
        pr = Project({self.J + "Person.java": self.ENTITY,
                      self.J + "Kind.java": "package a;\npublic enum Kind {\n    A, B;\n    public String dbValue() { return name(); }\n}\n"})
        sm.fix_openjpa_enum_strategies(pr.root)
        s = pr[self.J + "Person.java"]
        self.assertIn("@Enumerated(EnumType.STRING)", s)
        self.assertNotIn("Strategy", s)
        self.assertFalse(pr.exists(self.J + "KindConverter.java"))

    def test_openjpa_extensions_are_removed(self):
        dic = "package a;\nimport org.apache.openjpa.jdbc.sql.DB2Dictionary;\npublic class MyDictionary extends DB2Dictionary {}\n"
        test = "package a;\nclass MyDictionaryTest { MyDictionary d = new MyDictionary(); }\n"
        pr = Project({self.J + "MyDictionary.java": dic, self.T + "MyDictionaryTest.java": test})
        sm.remove_openjpa_subclasses(pr.root)
        self.assertFalse(pr.exists(self.J + "MyDictionary.java") or pr.exists(self.T + "MyDictionaryTest.java"))
        pr = Project({self.J + "MyDictionary.java": dic, self.T + "MyDictionaryTest.java": test, self.J + "B.java": "package a;\nclass B { MyDictionary d; }\n"})
        _, todo = sm.remove_openjpa_subclasses(pr.root)
        self.assertTrue(pr.exists(self.J + "MyDictionary.java") and pr.exists(self.T + "MyDictionaryTest.java"))
        self.assertIn("still used by", todo[0])

    def test_provider_tests(self):
        t = ("package a;\n@SpringBootTest\nclass %sTest {\n    @Test\n    void provider() {\n        assertThat(JpaUtil.providerName(em)).contains(\"%s\");\n"
             "    }\n\n    @Test\n    void saves() {}\n}\n")
        pr = Project({self.T + "OldTest.java": t % ("Old", "openjpa"), self.T + "NewTest.java": t % ("New", "hibernate")})
        sm.fix_openjpa_provider_tests(pr.root)
        self.assertFalse(pr.exists(self.T + "OldTest.java"))
        pr = Project({self.T + "OldTest.java": t % ("Old", "openjpa")})
        sm.fix_openjpa_provider_tests(pr.root)
        self.assertEqual(t % ("Old", "hibernate"), pr[self.T + "OldTest.java"])

    def test_unwrapped_connection(self):
        pr = Project({"pom.xml": pom("<dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency>"), self.J + "Dao.java": """\
            package a;
            import java.sql.Connection;
            class Dao {
                void a() throws Exception {
                    Connection c = em.unwrap(Connection.class);
                    c.commit();
                    c.close();
                }
                void b() throws Exception {
                    try (Connection c = em.unwrap(Connection.class)) {
                        use(c);
                    }
                }
            }
            """})
        sm.fix_jdbc_connections(pr.root)
        s = pr[self.J + "Dao.java"]
        self.assertEqual(2, s.count("Connection c = em.unwrap(Session.class).doReturningWork(connection -> connection);"))
        self.assertIn("import org.hibernate.Session;", s)
        self.assertIn("connection -> connection);\n        use(c);\n    }", s)
        self.assertNotIn("close()", s)
        self.assertNotIn("try", s)
        self.assertEqual(s.count("{"), s.count("}"))

    def test_property_keys_as_test_data(self):
        t = 'package a;\nclass MapTest {\n    @Test void parse() {\n        assertThat(parse("{openjpa.Log=none}")).containsKeys("openjpa.Log");\n    }\n}\n'
        pr = Project({self.T + "MapTest.java": t})
        self.assertEqual([], sm.cm_openjpa_code_props(pr.root)[1])
        self.assertEqual(t, pr[self.T + "MapTest.java"])

    def test_entity_named_in_a_comment(self):
        pr = Project({self.J + "Rules.java": '/** Checks @Entity classes. */\npublic final class Rules { String s = "@Entity"; }\n',
                      self.J + "E.java": "@Entity\npublic class E {}\n"})
        self.assertEqual(["E"], list(sm._entity_classes(pr.root)))


class KnownFailuresTest(unittest.TestCase):
    """Tests that fail before the migration, and what OpenRewrite's recipes for older Boot lines add."""
    XML = ('<testsuite><testcase classname="a.OldTest" name="bad"><failure type="x.E">m</failure></testcase>'
           '<testcase classname="a.OldTest" name="good"/><testcase classname="a.B" name="err"><error type="y.E"/></testcase></testsuite>')

    def test_failing_tests_from_the_reports(self):
        pr = Project({"m/pom.xml": pom(), "m/target/surefire-reports/TEST-a.OldTest.xml": self.XML})
        self.assertEqual({"a.OldTest#bad": "x.E", "a.B#err": "y.E"}, sm.failing_tests(pr.root, pr.root / "none.log"))

    def test_version_from_a_property(self):
        pr = Project({"pom.xml": "<project><properties><spring-boot.version>2.7.18</spring-boot.version></properties><dependencyManagement><dependencies>"
                                 "<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-dependencies</artifactId>"
                                 "<version>${spring-boot.version}</version><type>pom</type><scope>import</scope></dependency></dependencies>"
                                 "</dependencyManagement></project>\n"})
        self.assertIn("2.7.18", str(sm.detect_build(pr.root)))

    def test_recipe_additions_are_undone(self):
        java, cfg = "src/main/java/a/C.java", "src/main/resources/application.properties"
        pr = Project({java: "package a;\n\n@Component\npublic class C {}\n", cfg: "spring.datasource.username=u\nspring.liquibase.user=x\n"})
        before = sm.java_snapshot(pr.root)
        old = pr[java], pr[cfg]
        (pr.root / java).write_text("package a;\n\nimport org.springframework.boot.sql.init.dependency.DependsOnDatabaseInitialization;\n\n"
                                    "@Component\n@DependsOnDatabaseInitialization\npublic class C {}\n")
        (pr.root / cfg).write_text(old[1] + "spring.liquibase.username=${spring.datasource.username}\n")
        self.assertEqual(2, len(sm.undo_recipe_additions(pr.root, before)))
        self.assertEqual(old[1], pr[cfg])
        self.assertNotIn("DependsOnDatabaseInitialization", pr[java])


class OwnParentPomTest(unittest.TestCase):
    """A company parent that imports Boot's BOM, and what the jump to Boot 3 needs around it."""
    J, T = "src/main/java/a/", "src/test/java/a/"
    PARENT = ("<project>\n  <properties>\n    <boot.line>2.7.18</boot.line>\n    <cloud.train>2021.0.9</cloud.train>\n    <querydsl.version>5.0.0</querydsl.version>\n"
              "    <h2.version>1.4.200</h2.version>\n    <xjc.version>3.3.1</xjc.version>\n  </properties>\n  <dependencyManagement>\n    <dependencies>\n"
              "      <dependency>\n        <groupId>org.springframework.boot</groupId>\n        <artifactId>spring-boot-dependencies</artifactId>\n        <version>${boot.line}</version>\n"
              "        <type>pom</type>\n        <scope>import</scope>\n      </dependency>\n"
              "      <dependency>\n        <groupId>org.springframework.cloud</groupId>\n        <artifactId>spring-cloud-dependencies</artifactId>\n        <version>${cloud.train}</version>\n"
              "        <type>pom</type>\n        <scope>import</scope>\n      </dependency>\n"
              "      <dependency>\n        <groupId>com.querydsl</groupId>\n        <artifactId>querydsl-jpa</artifactId>\n        <version>${querydsl.version}</version>\n      </dependency>\n"
              "    </dependencies>\n  </dependencyManagement>\n  <build><pluginManagement><plugins><plugin>\n    <groupId>org.apache.cxf</groupId>\n"
              "    <artifactId>cxf-xjc-plugin</artifactId>\n    <version>${xjc.version}</version>\n  </plugin></plugins></pluginManagement></build>\n</project>\n")

    def test_used_version_properties_stay(self):
        pr = Project({"pom.xml": self.PARENT})
        sm.cm_stale_version_pins(pr.root)
        self.assertIn("<querydsl.version>5.0.0<", pr["pom.xml"])                  # ${querydsl.version} is used and nobody else defines it
        self.assertNotIn("h2.version", pr["pom.xml"])
        pr = Project({"pom.xml": pom("<dependency><artifactId>x</artifactId><version>${mockito.version}</version></dependency>")})
        sm.cm_stale_version_pins(pr.root)
        self.assertNotIn("<mockito.version>", pr["pom.xml"])                       # Boot's parent defines it

    def test_versions_behind_own_property_names(self):
        pr = Project({"pom.xml": self.PARENT})
        sm.bump_boot(pr.root, "4.0.1")
        sm.fix_spring_cloud_train(pr.root, "4.0")
        sm.fix_cxf_generators(pr.root)
        s = pr["pom.xml"]
        self.assertIn("<boot.line>4.0.1<", s)
        self.assertRegex(s, r"<cloud\.train>2025\.1\.")
        self.assertRegex(s, r"<xjc\.version>4\.")
        self.assertEqual([], sm.fix_cxf_generators(pr.root))

    def test_querydsl_version_of_the_parent_is_used(self):
        pr = Project({"pom.xml": self.PARENT, "m/pom.xml": "<project>\n  <dependencies>\n    <dependency>\n      <groupId>com.querydsl</groupId>\n"
                                                           "      <artifactId>querydsl-jpa</artifactId>\n    </dependency>\n  </dependencies>\n</project>\n"})
        sm.fix_third_party(pr.root)
        self.assertIn("<artifactId>querydsl-jpa</artifactId>\n      <classifier>jakarta</classifier>\n    </dependency>", pr["m/pom.xml"])
        self.assertIn("<artifactId>querydsl-jpa</artifactId>\n        <classifier>jakarta</classifier>", pr["pom.xml"])

    def test_validation_xml_keeps_own_classes(self):
        f, p = "src/main/resources/META-INF/validation.xml", "src/main/resources/META-INF/persistence.xml"
        own = ("<validation-config>\n    <traversable-resolver>a.Mine</traversable-resolver>\n    <parameter-name-provider>a.Names</parameter-name-provider>\n"
               "    <property name=\"x\">y</property>\n</validation-config>\n")
        unit = "<persistence>\n  <persistence-unit name=\"u\">\n  </persistence-unit>\n</persistence>\n"
        pr = Project({f: own, p: unit})
        before = sm.java_snapshot(pr.root)
        (pr.root / f).write_text("<validation-config>\n    <traversable-resolver>org.hibernate.validator.X</traversable-resolver>\n    <property name=\"x\">y</property>\n</validation-config>\n")
        (pr.root / p).write_text(unit.replace("  </persistence-unit>", "    <shared-cache-mode>NONE</shared-cache-mode>\n  </persistence-unit>"))
        sm.undo_recipe_additions(pr.root, before)
        self.assertEqual(own, pr[f])
        self.assertEqual(unit, pr[p])

    def test_dialect_column_types(self):
        pr = Project({self.J + "MyDialect.java": """\
            package a;
            import java.sql.Types;
            import org.hibernate.dialect.DB2Dialect;
            import org.hibernate.type.LongType;
            /** Maps {@code LongType}. */
            public class MyDialect extends DB2Dialect {
                static final int LEN = 1;
                public MyDialect() {
                    super();
                    registerColumnType(Types.BIGINT, "bigint");
                    registerColumnType(Types.CHAR, LEN, "char");
                    registerHibernateType(Types.BIGINT, LongType.INSTANCE.getName());
                }
            }
            """})
        _, todo = sm.fix_custom_dialects(pr.root)
        s = pr[self.J + "MyDialect.java"]
        self.assertEqual([], todo)
        self.assertNotIn("import org.hibernate.type.LongType;", s)
        self.assertNotIn("public MyDialect()", s)
        self.assertIn('ddlTypes.addDescriptor(new DdlTypeImpl(Types.BIGINT, "bigint", this));', s)
        self.assertIn('.withTypeCapacity(LEN, "char").build());', s)
        self.assertIn("if (jdbcTypeCode == Types.BIGINT)", s)
        self.assertEqual(([], []), sm.fix_custom_dialects(pr.root))

    def test_batch_explorer_transaction_manager(self):
        pr = Project({self.J + "B.java": """\
            package a;
            class B {
                @Bean
                JobExplorer explorer() throws Exception {
                    JobExplorerFactoryBean f = new JobExplorerFactoryBean();
                    f.setDataSource(ds);
                    return f.getObject();
                }
            }
            """})
        sm.fix_batch5_explorer(pr.root)
        s = pr[self.J + "B.java"]
        self.assertIn("explorer(PlatformTransactionManager transactionManager) throws", s)
        self.assertIn("        f.setTransactionManager(transactionManager);\n", s)
        self.assertEqual(([], []), sm.fix_batch5_explorer(pr.root))

    def test_mocked_entity_manager(self):
        pr = Project({self.J + "MyFactory.java": "package a;\npublic class MyFactory extends JpaRepositoryFactory {}\n",
                      self.T + "FactoryTest.java": "package a;\nimport static org.mockito.Mockito.mock;\nimport jakarta.persistence.EntityManager;\nclass FactoryTest {\n"
                                                   "    void x() {\n        EntityManager em = mock(EntityManager.class);\n        new MyFactory(em);\n    }\n}\n",
                      self.T + "OtherTest.java": "package a;\nclass OtherTest { EntityManager em = mock(EntityManager.class); }\n"})
        self.assertEqual(1, len(sm.fix_mocked_entity_managers(pr.root)))
        s = pr[self.T + "FactoryTest.java"]
        self.assertIn("        when(em.getEntityManagerFactory()).thenReturn(mock(EntityManagerFactory.class));\n", s)
        self.assertIn("import static org.mockito.Mockito.when;", s)

    def test_import_only_a_comment_uses(self):
        pr = Project({self.J + "C.java": "package a;\n\nimport x.y.Gone;\n\n/** Replaces {@link Gone}. */\nclass C {}\n"})
        log = pr.root / "b.log"
        log.write_text(f"[ERROR] {pr.root / (self.J + 'C.java')}:[3,11] cannot find symbol\n  symbol:   class Gone\n  location: package x.y\n")
        self.assertEqual(1, len(sm.autofix_compile_errors(pr.root, log)))
        self.assertNotIn("import x.y.Gone", pr[self.J + "C.java"])

    def test_wrapped_lines_are_the_same_code(self):
        self.assertTrue(sm._same_code("class A { int a(int x, int y) { return x; } }", "class A {\n  int a(\n      int x, int y) {\n    return x; }\n}\n"))
        self.assertFalse(sm._same_code("class A { int a; }", "class A { long a; }"))

    def test_finished_stages_are_remembered(self):
        import subprocess
        pr = Project({"a.txt": "1\n"})
        run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a], cwd=pr.root, check=True, capture_output=True)
        run("init", "-q")
        run("add", "-A")
        run("commit", "-q", "-m", "one")
        sm._mark_stage_done(pr.root, "1-x")
        self.assertEqual({"1-x"}, sm._stages_done(pr.root))
        run("checkout", "-q", "--orphan", "other")
        run("commit", "-q", "-m", "two")
        self.assertEqual(set(), sm._stages_done(pr.root))                          # not in the history of this branch


class MappingShapeTest(unittest.TestCase):
    """What OpenJPA stores without an annotation, how it names it and in which format - probed against Hibernate 5.6, 6.6 and 7.4."""
    B = "src/main/java/a/"

    def run_on(self, fn, files, db="h2", ns="javax", **others):
        head = f"package a;\n\nimport java.util.*;\nimport {ns}.persistence.*;\n\n"
        pr = Project({"pom.xml": pom(), **{self.B + n + ".java": head + t for n, t in files.items()}, **others})
        self.addCleanup(pr.close)
        with unittest.mock.patch.object(sm, "_openjpa_database", lambda r: db):
            changes, todo = fn(pr.root)
            after = {p: p.read_text() for p in pr.root.rglob("*.java")}
            self.assertEqual([], fn(pr.root)[0])                                            # a second run has nothing to do
        self.assertEqual(after, {p: p.read_text() for p in pr.root.rglob("*.java")})
        return pr, changes, todo

    def test_attributes_openjpa_does_not_store(self):
        pr, _, _ = self.run_on(sm.fix_unmapped_attributes, {
            "Plain": "public class Plain { }\n", "Ser": "public class Ser implements java.io.Serializable { }\n",
            "E": "@Entity\npublic class E {\n    @Id\n    private Long id;\n    private String name;\n    private Plain plain;\n    private Ser ser;\n"
                 "    private List<String> notes;\n    private final String key = \"k\";\n    private static int count;\n    @OneToMany\n    private List<E> kids;\n}\n"})
        e = pr[self.B + "E.java"]
        for x in ("private Plain plain;", "private List<String> notes;", 'private final String key = "k";'):
            self.assertIn("    @Transient\n    " + x, e)
        self.assertEqual(3, e.count("@Transient"))

    def test_getters_without_a_setter(self):
        src = ("%spublic class E%s {\n    private Long id;\n    private String name;\n    @Id\n    public Long getId() { return id; }\n    public void setId(Long i) { id = i; }\n"
               "    public String getName() { return name; }\n    public void setName(String n) { name = n; }\n    public String getLabel() { return id + name; }\n}\n")
        pr, _, _ = self.run_on(sm.fix_unmapped_attributes, {"E": src % ("@Entity\n", "")})
        self.assertIn("    @Transient\n    public String getLabel()", pr[self.B + "E.java"])
        self.assertEqual(1, pr[self.B + "E.java"].count("@Transient"))
        pr, changes, _ = self.run_on(sm.fix_unmapped_attributes, {"E": src % ("@Entity\n", " extends Base"), "Base": "@MappedSuperclass\npublic class Base { }\n"})
        self.assertEqual([], changes)                                                       # the setter may be in the superclass

    def test_serialized_attributes(self):
        pr, _, todo = self.run_on(sm.fix_unmapped_attributes, {
            "E": "@Entity\npublic class E {\n    @Id\n    private Long id;\n    private UUID token;\n    private Locale lang;\n    @Column(name = \"TAGS\")\n    private String[] tags;\n"
                 "    private byte[] data;\n    @Convert(converter = C.class)\n    private UUID own;\n    private F ref;\n}\n",
            "F": "@Entity\npublic class F implements java.io.Serializable {\n    @Id\n    private Long id;\n}\n"})
        e, place = pr[self.B + "E.java"], sm._semantics_location(pr.root)
        self.assertIn("@Convert(converter = SerializedAttributes.OfUUID.class)\n    private UUID token;", e)
        self.assertIn("@Convert(converter = SerializedAttributes.OfLocale.class)\n    private Locale lang;", e)
        self.assertIn("SerializedAttributes.OfStringArray.class)\n    private String[] tags;", e)
        self.assertEqual(4, e.count("@Convert("))
        gen = (place[0] / "SerializedAttributes.java").read_text()
        self.assertIn("implements AttributeConverter<String[], byte[]>", gen)
        self.assertEqual(1, len(todo))
        self.assertIn("E.ref refers to the entity F without @ManyToOne", todo[0])

    def test_keyword_columns(self):
        e = {"E": "@Entity\npublic class E {\n    @Id\n    private Long id;\n    private String group;\n    @Column(name = \"ORDER\")\n    private int nr;\n"
                  "    @Column(length = 5)\n    private String from;\n    private String name;\n}\n"}
        s = self.run_on(sm.fix_invalid_column_names, e)[0][self.B + "E.java"]
        self.assertIn('@Column(name = "group0")\n    private String group;', s)
        self.assertIn('@Column(name = "ORDER0")\n    private int nr;', s)
        self.assertRegex(s, r'@Column\([^)]*name = "from0"[^)]*\)\n    private String from;')
        self.assertIn("    private int nr;\n    @Column(", s)
        self.assertEqual([], self.run_on(sm.fix_invalid_column_names, e, db="db2")[1])
        s = self.run_on(sm.fix_invalid_column_names, e, db="db2", **{"src/test/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:t\n"})[0][self.B + "E.java"]
        self.assertIn('@Column(name = "\\"GROUP\\"")\n    private String group;', s)

    def test_concrete_collections(self):
        pr, _, todo = self.run_on(sm.fix_concrete_collections, {
            "E": "@Entity\npublic class E {\n    @Id\n    private Long id;\n    @OneToMany\n    private ArrayList<E> kids = new ArrayList<>();\n    @ElementCollection\n"
                 "    private TreeSet<String> tags = new TreeSet<>();\n    @ElementCollection\n    private SortedSet<String> by = new TreeSet<>(new ByLen());\n    private ArrayList<String> blob;\n"
                 "    public ArrayList<E> getKids() { return kids; }\n    public void setKids(ArrayList<E> k) { kids = k; }\n    public ArrayList<String> getBlob() { return blob; }\n}\n",
            "S": "public class S {\n    int n(E e) {\n        ArrayList<E> k = e.getKids();\n        ArrayList<String> b = e.getBlob();\n        return k.size();\n    }\n}\n"})
        e = pr[self.B + "E.java"]
        self.assertIn("private List<E> kids = new ArrayList<>();", e)
        self.assertIn("public List<E> getKids()", e)
        self.assertIn("public void setKids(List<E> k)", e)
        self.assertIn("@SortNatural\n    private SortedSet<String> tags = new TreeSet<>();", e)
        self.assertIn("private ArrayList<String> blob;", e)
        self.assertIn("public ArrayList<String> getBlob()", e)
        self.assertIn("        List<E> k = e.getKids();\n        ArrayList<String> b = e.getBlob();", pr[self.B + "S.java"])
        self.assertTrue(len(todo) == 1 and "E.by is sorted by a Comparator" in todo[0], todo)

    def test_secondary_rows(self):
        one = "@Entity\n@SecondaryTable(name = \"X\")\npublic class E {\n    @Id\n    private Long id;\n}\n"
        two = "@Entity\n@SecondaryTables({@SecondaryTable(name = \"X\"), @SecondaryTable(name = \"Y\")})\npublic class E {\n    @Id\n    private Long id;\n}\n"
        pr, _, _ = self.run_on(sm.fix_secondary_rows, {"E": one})
        self.assertIn('@org.hibernate.annotations.Table(appliesTo = "X", optional = false)\n@SecondaryTable(name = "X")', pr[self.B + "E.java"])
        pr2, _, _ = self.run_on(sm.fix_secondary_rows, {"E": two})
        self.assertIn("@org.hibernate.annotations.Tables({@org.hibernate.annotations.Table(", pr2[self.B + "E.java"])
        for p, n in ((pr, 1), (pr2, 2)):                                                    # the Boot 3 stage
            f = p.root / (self.B + "E.java")
            f.write_text(f.read_text().replace("javax.", "jakarta."))
            sm.fix_secondary_rows(p.root)
            s = f.read_text()
            self.assertEqual(n, s.count("@SecondaryRow(table = "))
            self.assertNotIn("annotations.Table", s)
            self.assertEqual(n == 2, "@SecondaryRows({@SecondaryRow(" in s)
            self.assertEqual([], sm.fix_secondary_rows(p.root)[0])

    def test_uuid_generators(self):
        e = "@Entity\npublic class E {\n    @Id\n    @GeneratedValue(generator = \"%s\")\n    private String id;\n}\n"
        pr, _, todo = self.run_on(sm.fix_uuid_generators, {"E": e % "uuid-hex"})
        dir_, pkg = sm._semantics_location(pr.root)
        self.assertIn(f'@GenericGenerator(name = "uuid-hex", strategy = "{pkg}.UuidHexGenerator")', pr[self.B + "E.java"])
        self.assertTrue((dir_ / "UuidHexGenerator.java").exists())
        self.assertEqual([], todo)
        _, changes, todo = self.run_on(sm.fix_uuid_generators, {"E": e % "uuid-string"})
        self.assertEqual(([], 1), (changes, len(todo)))
        self.assertEqual(([], []), self.run_on(sm.fix_uuid_generators, {"E": e % "ORDER_SEQ"})[1:])

    def test_char_discriminators(self):
        files = {"A": "@Entity\n@DiscriminatorColumn(name = \"K\", discriminatorType = DiscriminatorType.CHAR)\n@DiscriminatorValue(\"A\")\npublic class A {\n    @Id\n    private Long id;\n}\n",
                 "B": "@Entity\n@DiscriminatorValue(\"B\")\npublic class B extends A {\n}\n",
                 "C": "@Entity\n@DiscriminatorValue(\"B\")\npublic class C {\n    @Id\n    private Long id;\n}\n"}
        pr, _, _ = self.run_on(sm.fix_char_discriminators, files)
        self.assertIn('DiscriminatorType.INTEGER)\n@DiscriminatorValue("65")', pr[self.B + "A.java"])
        self.assertIn('@DiscriminatorValue("66")', pr[self.B + "B.java"])
        self.assertIn('@DiscriminatorValue("B")', pr[self.B + "C.java"])
        self.assertEqual([], self.run_on(sm.fix_char_discriminators, files, db="db2")[1])

    def test_char_ids(self):
        src = "@Entity\npublic class %s {\n    @Id\n    @Column(name = \"NO\"%s)\n    private %s no;\n}\n"
        files = {"A": src % ("A", ', columnDefinition = "CHAR(8)"', "String"), "V": src % ("V", ', columnDefinition = "VARCHAR(8)"', "String"),
                 "N": src % ("N", ', columnDefinition = "CHAR(8)"', "Long"), "D": src % ("D", "", "String"), "W": src % ("W", "", "String"),
                 "U": src % ("U", "", "String"), "K": "@Embeddable\npublic class K implements java.io.Serializable {\n    @Column(columnDefinition = \"CHAR(4)\")\n    private String part;\n    private Integer nr;\n}\n",
                 "Z": "@Entity\npublic class Z {\n    @EmbeddedId\n    private K id;\n    @Column(columnDefinition = \"CHAR(4)\")\n    private String code;\n}\n"}
        ddl = {"src/main/resources/schema.sql": "create table D (NO CHAR(8) not null, primary key (NO));\ncreate table W (NO VARCHAR(8) not null);\n"}
        pr, _, _ = self.run_on(sm.fix_char_ids, files, **ddl)
        pkg = sm._semantics_location(pr.root)[1]
        got = {n for n in files if "TrimmedIdType" in pr[self.B + n + ".java"]}
        self.assertEqual({"A", "D", "K"}, got)
        self.assertIn(f'@Type(type = "{pkg}.TrimmedIdType")\n    private String no;', pr[self.B + "A.java"])
        _, changes, _ = self.run_on(sm.fix_char_ids, files, db="db2", **ddl)                # DB2 compares VARCHAR without trailing blanks as well
        self.assertIn("String ids whose column type is not in the sources: U.no", " ".join(changes))
        for f in pr.root.rglob("*.java"):                                                   # the Boot 3 stage, OpenRewrite was at the annotation
            f.write_text(f.read_text().replace("javax.", "jakarta.").replace(f'@Type(type = "{pkg}.TrimmedIdType")', "@Type(TrimmedIdType.class)"))
        sm.fix_char_ids(pr.root)
        self.assertIn("@JavaType(TrimmedIdType.class)\n    private String no;", pr[self.B + "A.java"])
        self.assertIn(f"import {pkg}.TrimmedIdType;", pr[self.B + "A.java"])
        self.assertNotIn("annotations.Type;", pr[self.B + "A.java"])
        self.assertIn("extends StringJavaType", (sm._semantics_location(pr.root)[0] / "TrimmedIdType.java").read_text())
        self.assertEqual([], sm.fix_char_ids(pr.root)[0])

    def test_nested_entity(self):
        pr, _, _ = self.run_on(sm.fix_nested_entity_tables, {
            "O": "public class O {\n    void x() { }\n    @Entity\n    public static class In {\n        @Id\n        Long id;\n    }\n    @Entity\n    @Table(name = \"T\")\n    public static class Own {\n        @Id\n        Long id;\n    }\n}\n",
            "E": "@Entity\npublic class E {\n    @Id\n    Long id;\n}\n"})
        self.assertIn('    @Table(name = "\\"O$In\\"")\n    @Entity\n    public static class In', pr[self.B + "O.java"])
        self.assertEqual(2, pr[self.B + "O.java"].count("@Table("))
        self.assertNotIn("@Table", pr[self.B + "E.java"])

    def test_map_with_a_key_attribute(self):
        pr = Project({"pom.xml": pom(), self.B + "E.java": "package a;\nimport java.util.*;\nimport javax.persistence.*;\n@Entity\npublic class E {\n    @Id\n    private Long id;\n"
                      "    @OneToMany\n    @MapKey(name = \"name\")\n    private Map<String, F> byName;\n    @OneToMany\n    @MapKeyColumn(name = \"KK\")\n    private Map<String, F> byKey;\n}\n",
                      self.B + "F.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class F {\n    @Id\n    private Long id;\n    private String name;\n}\n"})
        self.addCleanup(pr.close)
        with unittest.mock.patch.object(sm, "_openjpa_database", lambda r: "h2"):
            sm.fix_openjpa_default_names(pr.root)
        by_name, by_key = pr[self.B + "E.java"].split("byName;")
        self.assertNotIn("value_id", by_name.lower())
        self.assertIn("value_id", by_key.lower())

    def test_jdbc_connections(self):
        svc = ("public class S {\n    @PersistenceContext\n    EntityManager em;\n    javax.sql.DataSource ds;\n    void a() throws Exception {\n"
               "        try (Connection c = em.unwrap(Connection.class)) { c.commit(); }\n        Connection d = ds.getConnection();\n        Connection e = ds.unwrap(Connection.class);\n    }\n"
               "    void b() {\n        Connection c = (Connection) org.apache.openjpa.persistence.OpenJPAPersistence.cast(em).getConnection();\n    }\n}\n")
        pr = Project({"pom.xml": pom(), self.B + "S.java": "package a;\n\nimport java.sql.Connection;\nimport javax.persistence.*;\n\n" + svc,
                      self.B + "E.java": "package a;\nimport javax.persistence.*;\n@Entity\npublic class E {\n    @Id\n    Long id;\n}\n"})
        self.addCleanup(pr.close)
        sm.cm_openjpa_api(pr.root)
        sm.fix_jdbc_connections(pr.root)
        s = pr[self.B + "S.java"]
        self.assertEqual(2, s.count("Connection c = em.unwrap(Session.class).doReturningWork(connection -> connection);"))
        self.assertIn("ds.getConnection();\n        Connection e = ds.unwrap(Connection.class);", s)
        self.assertNotIn("openjpa", s)
        self.assertEqual([], sm.fix_jdbc_connections(pr.root)[0])

    def test_casts_of_collections(self):
        pr, _, todo = self.run_on(sm.fix_collection_casts, {
            "E": "@Entity\npublic class E {\n    @Id\n    Long id;\n    @OneToMany\n    private List<E> kids;\n    @Transient\n    private List<E> tmp;\n"
                 "    public List<E> getKids() { return kids; }\n    public List<E> getTmp() { return tmp; }\n}\n",
            "S": "public class S {\n    int a(E e) {\n        ArrayList<E> k = (ArrayList<E>) e.getKids();\n        return k.size();\n    }\n"
                 "    void b(E e) {\n        ArrayList<E> k = (ArrayList<E>) e.getKids();\n        k.add(e);\n    }\n"
                 "    void c(E e) {\n        ArrayList<E> k = (ArrayList<E>) e.getKids();\n        k.add(e);\n        use(k);\n    }\n"
                 "    void d(E e) {\n        ArrayList<E> k = (ArrayList<E>) e.getTmp();\n        Object o = ((ArrayList<E>) e.getKids()).clone();\n    }\n}\n"})
        a, b, c, d = pr[self.B + "S.java"].split("    }\n")[:4]
        self.assertIn("ArrayList<E> k = new ArrayList<>(e.getKids());", a)
        self.assertIn("        List<E> k = e.getKids();\n        k.add(e);", b)
        self.assertIn("ArrayList<E> k = (ArrayList<E>) e.getKids();", c)
        self.assertIn("(ArrayList<E>) e.getTmp();", d)
        self.assertIn("(new ArrayList<>(e.getKids())).clone()", d)
        self.assertEqual(1, len(todo))


class PlainHibernateTest(unittest.TestCase):
    """What the generated listeners did, as ordinary JPA code and annotations (each case run on OpenJPA and Hibernate 5.6, 6.6, 7.4)."""
    B = "src/main/java/a/"
    PARENT = """@Entity
public class Par {
    @Id
    private Long id;
    @OneToMany(mappedBy = "par", cascade = CascadeType.ALL)
    private List<Kid> kids = new ArrayList<>();
    public List<Kid> getKids() { return kids; }
}
"""
    CHILD = """@Entity
public class Kid {
    @Id
    private Long id;
    @ManyToOne%s
    private Par par;
    public Par getPar() { return par; }
    public void setPar(Par p) { par = p; }
}
"""

    def run_on(self, fn, body, child="", more=None, twice=True):
        head = "package a;\n\nimport java.util.*;\nimport javax.persistence.*;\n\n"
        files = {"Par": self.PARENT, "Kid": self.CHILD % child, "S": "public class S {\n    private EntityManager em;\n    private KidRepository repo;\n\n" + body + "}\n",
                 "KidRepository": "public interface KidRepository extends JpaRepository<Kid, Long> {\n}\n", **(more or {})}
        pr = Project({"pom.xml": pom(), **{self.B + n + ".java": head + t for n, t in files.items()}})
        self.addCleanup(pr.close)
        changes, todo = fn(pr.root)
        after = pr[self.B + "S.java"]
        if twice:
            self.assertEqual([], fn(pr.root)[0])
            self.assertEqual(after, pr[self.B + "S.java"])
        self.pr = pr
        return after, changes, todo

    def test_a_removed_child_leaves_the_collection(self):
        s, changes, todo = self.run_on(sm.fix_removed_children, """\
    void one(Kid k) {
        em.remove(k);
    }
    void loop(Par p) {
        for (Kid k : p.getKids())
            repo.delete(k);
    }
    void each(Par p) {
        p.getKids().forEach(em::remove);
    }
    void all(Par p) {
        repo.deleteAll(p.getKids());
    }
    void done(Kid k) {
        k.getPar().getKids().remove(k);
        em.remove(k);
    }
    void other(Map<String, Kid> m, Kid k) {
        m.remove(k);
    }
""")
        self.assertIn("    void one(Kid k) {\n        if (k.getPar() != null) {\n            k.getPar().getKids().remove(k);\n        }\n        em.remove(k);\n    }", s)
        self.assertIn("for (Kid k : new ArrayList<>(p.getKids())) {\n            if (k.getPar() != null) {\n                k.getPar().getKids().remove(k);\n            }\n"
                      "            repo.delete(k);\n        }", s)
        self.assertIn("p.getKids().forEach(em::remove);\n        p.getKids().clear();", s)
        self.assertIn("repo.deleteAll(p.getKids());\n        p.getKids().clear();", s)
        self.assertIn("    void done(Kid k) {\n        k.getPar().getKids().remove(k);\n        em.remove(k);\n    }", s)
        self.assertIn("    void other(Map<String, Kid> m, Kid k) {\n        m.remove(k);\n    }", s)
        self.assertEqual((4, []), (len(changes), todo))

    def test_no_cascade_no_change(self):
        self.PARENT = self.PARENT.replace(", cascade = CascadeType.ALL", "")
        s, changes, _ = self.run_on(sm.fix_removed_children, "    void one(Kid k) {\n        em.remove(k);\n    }\n")
        self.assertEqual([], changes)

    def test_the_child_is_removed_first(self):
        body = """\
    void a(Par p, List<Kid> l) {
        if (p != null) {
            em.remove(p);
        }
        for (Kid k : l) {
            em.remove(k);
        }
        log();
    }
    void b(Par p, Kid k) {
        em.remove(p);
        em.flush();
        em.remove(k);
    }
"""
        s, _, _ = self.run_on(sm.fix_removed_references, body, child="(optional = false)")
        self.assertIn("        for (Kid k : l) {\n            em.remove(k);\n        }\n        if (p != null) {\n            em.remove(p);\n        }\n        log();", s)
        self.assertIn("        em.remove(p);\n        em.flush();\n        em.remove(k);", s)
        self.assertEqual([], self.run_on(sm.fix_removed_references, body)[1])                # an optional one becomes NULL first

    def test_a_reference_to_the_removed_entity(self):
        body = "    void a(Kid k) {\n        em.remove(k.getPar());\n    }\n    void b(Kid k) {\n        em.remove(k.getPar());\n        em.remove(k);\n    }\n"
        s, _, todo = self.run_on(sm.fix_removed_references, body)
        self.assertEqual(1, s.count("em.remove(k.getPar());\n        k.setPar(null);"))
        self.assertEqual([], todo)
        s, changes, todo = self.run_on(sm.fix_removed_references, body, child="(optional = false)")
        self.assertEqual(([], 1), (changes, len(todo)))

    def test_persist_cascades_to_what_is_only_read(self):
        s, changes, todo = self.run_on(sm.fix_reference_cascades, "", child="(cascade = CascadeType.ALL, optional = false)")
        self.assertIn("@ManyToOne(cascade = {CascadeType.MERGE, CascadeType.REMOVE, CascadeType.REFRESH, CascadeType.DETACH}, optional = false)", self.pr[self.B + "Kid.java"])
        for before, after in (("(cascade = CascadeType.PERSIST)", "@ManyToOne\n"), ("(cascade = {PERSIST, MERGE})", "@ManyToOne(cascade = MERGE)\n"),
                              ("(optional = false, cascade = CascadeType.PERSIST)", "@ManyToOne(optional = false)\n")):
            self.run_on(sm.fix_reference_cascades, "", child=before)
            self.assertIn(after, self.pr[self.B + "Kid.java"])
        for creates in ("    Par p = new Par();\n", "    void a(@RequestBody Kid k) { }\n", "    void a() { mapper.map(this, Par.class); }\n"):
            s, changes, todo = self.run_on(sm.fix_reference_cascades, creates, child="(cascade = CascadeType.ALL)")
            self.assertEqual(([], 1), (changes, len(todo)), creates)

    def test_missing_rows_read_as_null(self):
        fn = lambda r: sm.fix_openjpa_semantics(r, "2.7", "null", compat="code")
        self.run_on(fn, "", child="(fetch = FetchType.LAZY)")
        kid = self.pr[self.B + "Kid.java"]
        self.assertIn("    @NotFound(action = NotFoundAction.IGNORE)\n    @ManyToOne(fetch = FetchType.LAZY)", kid)
        self.assertIn("@DynamicUpdate\n@Entity", kid)
        self.assertNotIn("NotFound", self.pr[self.B + "Par.java"])
        self.assertTrue(sm._missing_refs_null(self.pr.root))
        self.assertEqual([], sm.fix_openjpa_semantics(self.pr.root, "3.5", compat="code")[0])  # kept without the option
        sm.fix_openjpa_semantics(self.pr.root, "3.5", "exception", compat="code")
        self.assertNotIn("NotFound", self.pr[self.B + "Kid.java"])
        self.assertFalse(sm._missing_refs_null(self.pr.root))

    def test_a_connection_is_not_closed(self):
        s, _, todo = self.run_on(sm.fix_jdbc_connections, """\
    int a() throws java.sql.SQLException {
        try (Connection c = em.unwrap(Connection.class); Statement s = c.createStatement()) {
            return s.executeUpdate("x");
        }
    }
    void b() {
        Connection c = null;
        try {
            c = em.unwrap(Connection.class);
            use(c);
        } catch (SQLException e) {
            throw new IllegalStateException(e);
        } finally {
            if (c != null) {
                try {
                    c.close();
                } catch (SQLException e) {
                    log(e);
                }
            }
        }
    }
    Connection c() {
        return em.unwrap(Connection.class);
    }
""")
        get = "em.unwrap(Session.class).doReturningWork(connection -> connection)"
        self.assertIn(f"        Connection c = {get};\n        try (Statement s = c.createStatement()) {{", s)
        self.assertIn(f"        try {{\n            c = {get};\n            use(c);\n        }} catch (SQLException e) {{\n            throw new IllegalStateException(e);\n        }}\n    }}", s)
        self.assertIn(f"        return {get};", s)
        self.assertEqual(1, len(todo))

    def test_schema_created_by_hibernate(self):
        ann = "    @ElementCollection\n    private Set<String> tags;\n"
        par = self.PARENT.replace("    public List", ann + "    public List", 1)
        head = "package a;\nimport java.util.*;\nimport javax.persistence.*;\n"
        for setting, told in (("spring.jpa.hibernate.ddl-auto=create-drop\n", 1), ("spring.jpa.hibernate.ddl-auto=validate\n", 0)):
            pr = Project({"pom.xml": pom(), self.B + "Par.java": head + par, "src/main/resources/application.properties": setting})
            self.addCleanup(pr.close)
            changes, todo = sm.fix_ddl_foreign_keys(pr.root)
            self.assertEqual((1, told), (len(changes), len(todo)), todo)
            self.assertTrue(all("Par.tags" in x and "kids" not in x for x in todo))

    def test_no_return_at_the_end_of_a_reduced_method(self):
        t = ("class S {\n    void a() {\n        if (!isOpenJpaProvider(em)) {\n            log();\n            return;\n        }\n        em.foo();\n    }\n"
             "    void b() {\n        for (X x : l) {\n            if (isHibernateProvider(em)) {\n                return;\n            }\n            em.foo();\n        }\n    }\n}\n")
        new, n = sm._reduce_provider_branches(t)
        self.assertEqual(2, n)
        self.assertIn("    void a() {\n        log();\n    }\n", new)
        self.assertIn("for (X x : l) {\n            return;\n        }", new)


class Boot4LeftoversTest(unittest.TestCase):
    """What stays broken after OpenRewrite's Boot 4, Batch 6 and Jackson 3 recipes."""
    B = "src/main/java/a/"

    def project(self, files):
        pr = Project(files)
        self.addCleanup(pr.close)
        return pr

    def git(self, pr):
        for cmd in ("init -q", "add -A", "-c user.name=t -c user.email=t@example.invalid commit -qm base"):
            subprocess.run(["git", *cmd.split()], cwd=pr.root, check=True)

    def test_batch6_configuration(self):
        pr = self.project({"pom.xml": pom(), self.B + "Cfg.java": """package a;

import org.springframework.batch.core.configuration.JobRegistry;
import org.springframework.batch.core.configuration.support.JobRegistrySmartInitializingSingleton;
import org.springframework.batch.core.configuration.support.MapJobRegistry;
import org.springframework.batch.core.launch.JobOperator;
import org.springframework.batch.core.launch.support.TaskExecutorJobLauncher;
import org.springframework.batch.core.repository.JobRepository;
import org.springframework.batch.core.repository.explore.support.JobExplorerFactoryBean;
import org.springframework.batch.core.repository.support.JobRepositoryFactoryBean;

@Configuration
public class Cfg {

    @Bean
    public JobRegistry jobRegistry() {
        return new MapJobRegistry();
    }

    @Bean
    public JobRegistrySmartInitializingSingleton registrar(JobRegistry jobRegistry) {
        return new JobRegistrySmartInitializingSingleton(jobRegistry);
    }

    @Bean
    public JobRepository jobRepository(DataSource dataSource) throws Exception {
        JobRepositoryFactoryBean factory = new JobRepositoryFactoryBean();
        factory.setDataSource(dataSource);
        return factory.getObject();
    }

    @Bean
    public JobRepository jobExplorer(DataSource dataSource) throws Exception {
        JobExplorerFactoryBean factory = new JobExplorerFactoryBean();
        factory.setDataSource(dataSource);
        return factory.getObject();
    }

    @Bean
    public JobOperator launcher(JobRepository jobRepository) throws Exception {
        TaskExecutorJobLauncher launcher = new TaskExecutorJobLauncher();
        launcher.setJobRepository(jobRepository);
        return launcher;
    }
}
"""})
        changes, todo = sm.fix_batch6(pr.root)
        s = pr[self.B + "Cfg.java"]
        self.assertIn("launcher(JobRegistry jobRegistry, JobRepository jobRepository)", s)
        self.assertIn("new TaskExecutorJobOperator();\n        launcher.setJobRegistry(jobRegistry);", s)
        self.assertNotIn("JobExplorerFactoryBean factory", s)
        self.assertNotIn("registrar(", s)
        self.assertEqual(1, s.count("public JobRepository "))
        self.assertEqual([], todo)
        self.assertEqual([], sm.fix_batch6(pr.root)[0])

    def test_batch6_job_parameters(self):
        pr = self.project({"pom.xml": pom(), self.B + "P.java": 'package a;\n\nimport java.util.Map;\nimport org.springframework.batch.core.job.parameters.JobParameter;\n\nclass P {\n'
                           '    JobParameters p(Map<String, JobParameter<?>> map) {\n        map.put("day", new JobParameter<>(day, String.class));\n        return new JobParameters(map);\n    }\n}\n'})
        sm.fix_batch6(pr.root)
        s = pr[self.B + "P.java"]
        self.assertIn('map.put("day", new JobParameter<>("day", day, String.class));', s)
        self.assertIn("new JobParameters(new LinkedHashSet<>(map.values()))", s)
        self.assertIn("import java.util.LinkedHashSet;", s)
        sm.fix_batch6(pr.root)
        self.assertEqual(s, pr[self.B + "P.java"])

    def test_renamed_calls(self):
        def call(text, name, location):
            return sm._fix_renamed_call(text, text.index("." + name), name, location, set())[0]
        self.assertEqual("h.headerSet();", call("h.entrySet();", "entrySet", "variable h of type org.springframework.http.HttpHeaders"))
        jp = "class org.springframework.batch.core.job.parameters.JobParameters"
        self.assertEqual('p.getParameter("a");', call('p.getParameters().get("a");', "getParameters", jp))
        self.assertEqual('if ((p.getParameter("a") == null)) {}', call('if (!p.getParameters().containsKey("a")) {}', "getParameters", jp))
        self.assertEqual("p.parameters().size();", call("p.getParameters().size();", "getParameters", jp))
        self.assertEqual("for (JobParameter<?> e : p.parameters()) { x(e.name(), e.value()); }",
                         call("for (Map.Entry<String, JobParameter<?>> e : p.getParameters().entrySet()) { x(e.getKey(), e.getValue().getValue()); }", "getParameters", jp))
        self.assertIsNone(sm._fix_renamed_call("x.foo();", 1, "foo", "class a.Other", set()))

    def test_batch_constructors(self):
        t = "new StepExecution(\"s\", job, 3L);"
        self.assertEqual("new StepExecution(3L, \"s\", job);", sm._fix_batch_constructor(t, 0, "no suitable constructor found for StepExecution(String,JobExecution,long)", set())[0])
        done = 'new StepExecution(3L, "s", job);'
        self.assertIsNone(sm._fix_batch_constructor(done, 0, "no suitable constructor found for StepExecution(long,String,JobExecution)", set()))

    def test_own_mappers_keep_jackson2_defaults(self):
        pr = self.project({"pom.xml": pom(), self.B + "J.java": "package a;\n\nimport com.fasterxml.jackson.databind.DeserializationFeature;\nimport com.fasterxml.jackson.databind.ObjectMapper;\n\n"
                           "class J {\n    ObjectMapper m = new ObjectMapper().configure(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES, false);\n}\n",
                           self.B + "K.java": "package a;\n\nimport tools.jackson.databind.json.JsonMapper;\n\nclass K {\n    JsonMapper m = JsonMapper.builder().build();\n}\n"})
        self.git(pr)
        (pr.root / self.B / "J.java").write_text("package a;\n\nimport tools.jackson.databind.ObjectMapper;\nimport tools.jackson.databind.json.JsonMapper;\n\n"
                                                 "class J {\n    ObjectMapper m = JsonMapper.builder().build();\n}\n")
        self.assertEqual(1, len(sm.fix_own_json_mappers(pr.root, "HEAD")))
        s = pr[self.B + "J.java"]
        self.assertIn("JsonMapper.builderWithJackson2Defaults().disable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES).build();", s)
        self.assertIn("import tools.jackson.databind.DeserializationFeature;", s)
        self.assertIn("JsonMapper.builder().build()", pr[self.B + "K.java"])                # was written for Jackson 3
        self.assertEqual([], sm.fix_own_json_mappers(pr.root, "HEAD"))

    PARENT = """<project>
  <groupId>g</groupId><artifactId>parent</artifactId><version>1</version><packaging>pom</packaging>
  <modules><module>m</module></modules>
  <dependencyManagement><dependencies>
    <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-dependencies</artifactId><version>4.0.1</version><type>pom</type><scope>import</scope></dependency>
    <dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-dependencies</artifactId><version>2025.1.0</version><type>pom</type><scope>import</scope></dependency>
  </dependencies></dependencyManagement>
</project>
"""
    MODULE = """<project>
  <parent><groupId>g</groupId><artifactId>parent</artifactId><version>1</version></parent>
  <artifactId>m</artifactId>
  <dependencies>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-%s</artifactId>%s
    </dependency>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-actuator</artifactId>
      <version>4.0.0</version>
    </dependency>
  </dependencies>%s
</project>
"""

    def test_versions_the_parent_manages(self):
        cloud = "\n  <dependencyManagement>\n    <dependencies>\n      <dependency>\n        <groupId>org.springframework.cloud</groupId>\n        <artifactId>spring-cloud-dependencies</artifactId>\n" \
                "        <version>2025.1.0</version>\n        <type>pom</type>\n        <scope>import</scope>\n      </dependency>\n    </dependencies>\n  </dependencyManagement>"
        pr = self.project({"pom.xml": self.PARENT, "m/pom.xml": self.MODULE % ("web", "", "")})
        self.git(pr)
        (pr.root / "m/pom.xml").write_text(self.MODULE % ("webmvc", "\n      <version>4.0.1</version>", cloud))
        self.assertEqual(1, len(sm.fix_added_versions(pr.root, "HEAD")))
        self.assertEqual(self.MODULE % ("webmvc", "", ""), pr["m/pom.xml"].replace("</dependencies>\n\n</project>", "</dependencies>\n</project>"))   # the version of its own stays
        self.assertEqual([], sm.fix_added_versions(pr.root, "HEAD"))

    def test_jaxb_runtime_only_where_jaxb_is_used(self):
        jaxb = "    <dependency>\n      <groupId>org.glassfish.jaxb</groupId>\n      <artifactId>jaxb-runtime</artifactId>\n      <scope>runtime</scope>\n    </dependency>\n"
        module = self.MODULE % ("webmvc", "", "")
        files = {"pom.xml": self.PARENT, "m/pom.xml": module, "n/pom.xml": module, "n/src/main/java/a/X.java": "package a;\nimport jakarta.xml.bind.JAXBContext;\nclass X {}\n"}
        pr = self.project(files)
        self.git(pr)
        (pr.root / "pom.xml").write_text(self.PARENT.replace("</project>", "  <dependencies>\n" + jaxb + "  </dependencies>\n</project>"))
        for m in "mn":
            (pr.root / m / "pom.xml").write_text(module.replace("  </dependencies>\n</project>", jaxb + "  </dependencies>\n</project>"))
        self.assertEqual(2, len(sm._drop_added_jaxb_runtime(pr.root, "HEAD")))
        self.assertEqual((self.PARENT, module), (pr["pom.xml"], pr["m/pom.xml"]))
        self.assertIn("jaxb-runtime", pr["n/pom.xml"])

    def test_java_level_never_goes_down(self):
        for wanted, has, target in ((17, "21", 21), (17, "1.8", 17), (21, "11", 21), (None, None, 17), (17, "25", 21), (None, "17", 17)):
            self.assertEqual(target, sm.target_java(wanted, {"java_version": has}), (wanted, has))
        pr = self.project({"pom.xml": "<project><modules><module>m</module></modules></project>", "m/pom.xml": "<project><properties><java.version>21</java.version></properties></project>"})
        self.assertEqual(21, sm.target_java(17, sm.detect_build(pr.root)))

    def test_placeholders_of_a_jar_are_not_those_of_its_pom(self):
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            with zipfile.ZipFile(Path(d) / "a.jar", "w") as z:
                z.writestr("META-INF/maven/g/a/pom.xml", "<release>${minimum.java.version}</release>")
                z.writestr("beans.xml", "<bean value='${audit.url}'/>")
            self.assertEqual({"audit.url"}, sm.jar_placeholders(Path(d) / "a.jar"))

    def test_comments_are_no_findings(self):
        pr = self.project({"pom.xml": pom(), "src/main/resources/application.properties": "# openjpa.Log=none\n",
                           self.B + "A.java": "package a;\n/**\n * Was an org.apache.openjpa.persistence.OpenJPAQuery.\n */\nclass A {}\n"})
        self.assertEqual([], [k for k in sm.scan_counts(sm.scan(pr.root)) if "openjpa" in k])
        (pr.root / "src/main/resources/application.properties").write_text("openjpa.Log=none\n")
        self.assertIn("openjpa", " ".join(sm.scan_counts(sm.scan(pr.root))))

    def test_helper_methods_take_the_indentation_of_the_file(self):
        code = "    int a() {\n        return 1;\n    }\n"
        self.assertEqual("  int a() {\n    return 1;\n  }\n", sm._indent_as(code, "class S {\n  int b;\n}\n"))
        self.assertEqual("\tint a() {\n\t\treturn 1;\n\t}\n", sm._indent_as(code, "class S {\n\tint b;\n}\n"))
        self.assertEqual(code, sm._indent_as(code, "class S {\n    int b;\n}\n"))

    def test_boot_modules_javac_misses(self):
        pr = self.project({"pom.xml": pom(), self.B + "C.java": "package a;\nimport org.springframework.boot.batch.autoconfigure.BatchProperties;\nclass C {}\n"})
        f = pr.root / self.B / "C.java"
        log = pr.root / "build.log"
        log.write_text(f"[ERROR] COMPILATION ERROR :\n[ERROR] {f}:[2,48] package org.springframework.boot.batch.autoconfigure does not exist\n")
        g = "org.springframework.boot"
        with unittest.mock.patch.object(sm, "boot_managed_versions", return_value={(g, "spring-boot-jdbc"): "4", (g, "spring-boot-batch"): "4"}):
            self.assertEqual(1, len(sm.autofix_missing_boot_modules(pr.root, log, "4.0.1", pr.root)))
        self.assertIn("<artifactId>spring-boot-batch</artifactId>", pr["pom.xml"])
        with unittest.mock.patch.object(sm, "boot_managed_versions", return_value={(g, "spring-boot-batch"): "3"}):
            self.assertEqual([], sm.autofix_missing_boot_modules(pr.root, log, "3.5.1", pr.root))

    def test_annotation_added_in_a_replaced_line(self):
        old = "package a;\n\nimport org.springframework.context.annotation.Configuration;\n\n@Configuration\npublic class C {\n}\n"
        name, full = next((n, f) for n, f in sm._UNDO_ADDED.items() if n != "Configuration")
        pr = self.project({self.B + "C.java": old.replace("import org", f"import {full};\nimport org", 1).replace("@Configuration", f"@{name}\n@Configuration(proxyBeanMethods = false)")})
        sm.undo_recipe_additions(pr.root, {pr.root / self.B / "C.java": old})
        self.assertNotIn(name, pr[self.B + "C.java"])
