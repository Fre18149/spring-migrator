package com.acme.legacy;

import java.util.List;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;

public interface ParentRepository extends JpaRepository<Parent, Long> {
    @Query("select p from Parent p left join fetch p.children order by p.name")
    List<Parent> allWithChildren();

    @Query("select p from Parent p left join fetch p.children order by p.name")
    Page<Parent> pageWithChildren(Pageable pageable);
}
